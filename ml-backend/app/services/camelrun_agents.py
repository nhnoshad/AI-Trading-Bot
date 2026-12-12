"""camelRun durable agents over the Claude Managed Agents-compatible API.

camelRun serves the Claude Managed Agents API (beta ``managed-agents-2026-04-01``)
at https://run.camelai.com/anthropic. The official Anthropic SDK stays the client;
only the base URL (no ``/v1`` suffix) and the key change. The key is a camelRun
tenant key (``cr_live_...``) and stays on the server: it must never reach the
Chrome extension, the dashboard or trading_bot.db.

Docs: https://github.com/qaml-ai/run/blob/main/v2/docs/compat/anthropic-managed-agents.md
"""

from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass, field
from typing import List, Optional

from anthropic import Anthropic

from app.core.config import settings

logger = logging.getLogger(__name__)

CAMELRUN_BASE_URL = 'https://run.camelai.com/anthropic'
MANAGED_AGENTS_BETA = 'managed-agents-2026-04-01'
AGENT_TOOLSET = 'agent_toolset_20260401'
DEFAULT_MODEL = 'claude-sonnet-5-5'
DEFAULT_SYSTEM_PROMPT = (
    'You are the assistant of an AI trading signal bot. '
    'Answer in short, clear sentences.'
)

# Events of one turn: the reply, the terminal status and any error.
TURN_EVENT_TYPES = ['agent.message', 'session.status_idle', 'session.error']


class CamelrunError(RuntimeError):
    """camelRun could not open the session or finish the turn."""


def get_api_key() -> str:
    """The camelRun tenant key. Read from the environment, then from .env."""
    return (os.environ.get('CAMELRUN_API_KEY') or settings.CAMELRUN_API_KEY or '').strip()


def is_configured() -> bool:
    return bool(get_api_key())


def get_client(api_key: Optional[str] = None) -> Anthropic:
    """Anthropic SDK client pointed at camelRun. Key stays in this process."""
    key = (api_key if api_key is not None else get_api_key()).strip()
    if not key:
        raise CamelrunError(
            'CAMELRUN_API_KEY is empty. Put your camelRun tenant key (cr_live_...) '
            'in ml-backend/.env and try again.'
        )
    return Anthropic(base_url=CAMELRUN_BASE_URL, api_key=key)


@dataclass
class TurnResult:
    """What one user.message produced in the session."""

    session_id: str
    text: str
    stop_reason: str
    message_ids: List[str] = field(default_factory=list)
    idle_event_id: str = ''
    event_ids: List[str] = field(default_factory=list)


class CamelrunSession:
    """A cloud environment, an agent and one session on camelRun.

    The session is durable: every ``ask()`` on the same object continues the
    same conversation, so a follow-up sees the earlier turns.
    """

    def __init__(
        self,
        client: Optional[Anthropic] = None,
        model: str = DEFAULT_MODEL,
        name: str = 'Trading Bot Assistant',
        system: str = DEFAULT_SYSTEM_PROMPT,
        turn_timeout: float = 180.0,
        poll_interval: float = 2.0,
    ):
        self.client = client if client is not None else get_client()
        self.model = model
        self.name = name
        self.system = system
        self.turn_timeout = turn_timeout
        self.poll_interval = poll_interval
        self.environment_id = ''
        self.agent_id = ''
        self.session_id = ''

    def open(self) -> 'CamelrunSession':
        """Create the cloud environment, the agent and the session."""
        environment = self.client.beta.environments.create(
            name=self.name,
            config={'type': 'cloud'},
            betas=[MANAGED_AGENTS_BETA],
        )
        agent = self.client.beta.agents.create(
            name=self.name,
            model=self.model,
            system=self.system,
            tools=[{'type': AGENT_TOOLSET}],
            betas=[MANAGED_AGENTS_BETA],
        )
        session = self.client.beta.sessions.create(
            agent=agent.id,
            environment_id=environment.id,
            title=self.name,
            betas=[MANAGED_AGENTS_BETA],
        )
        self.environment_id = environment.id
        self.agent_id = agent.id
        self.session_id = session.id
        logger.info(
            'camelRun session %s (agent %s, environment %s, camelRun agent %s)',
            session.id, agent.id, environment.id,
            getattr(session, 'camelrun_agent_key', ''),
        )
        return self

    def ask(self, text: str) -> TurnResult:
        """Send one user.message and wait for agent.message plus session.status_idle."""
        if not self.session_id:
            raise CamelrunError('Call open() before ask().')

        seen = {event.id for event in self._turn_events()}

        sent = self.client.beta.sessions.events.send(
            self.session_id,
            events=[{
                'type': 'user.message',
                'content': [{'type': 'text', 'text': text}],
            }],
            betas=[MANAGED_AGENTS_BETA],
        )
        user_event_id = (sent.data[0].id if sent.data else '')

        deadline = time.monotonic() + self.turn_timeout
        while time.monotonic() < deadline:
            fresh = [event for event in self._turn_events() if event.id not in seen]

            error = next((e for e in fresh if e.type == 'session.error'), None)
            if error is not None:
                raise CamelrunError(
                    'camelRun session error: {kind}: {detail}'.format(
                        kind=getattr(getattr(error, 'error', None), 'type', 'unknown'),
                        detail=getattr(getattr(error, 'error', None), 'message', ''),
                    ).strip()
                )

            idle = next((e for e in fresh if e.type == 'session.status_idle'), None)
            if idle is not None:
                return self._finish_turn(user_event_id, fresh, idle)

            time.sleep(self.poll_interval)

        raise CamelrunError(
            'camelRun did not go idle within {0:.0f}s. Session {1} may still be running.'.format(
                self.turn_timeout, self.session_id
            )
        )

    def _turn_events(self) -> List:
        page = self.client.beta.sessions.events.list(
            self.session_id,
            types=TURN_EVENT_TYPES,
            order='asc',
            limit=100,
            betas=[MANAGED_AGENTS_BETA],
        )
        return list(page.data)

    def _finish_turn(self, user_event_id: str, fresh: List, idle) -> TurnResult:
        messages = [e for e in fresh if e.type == 'agent.message']
        text = '\n'.join(_text_of(event) for event in messages).strip()
        stop_reason = getattr(getattr(idle, 'stop_reason', None), 'type', 'unknown')

        if not messages or not text:
            raise CamelrunError(
                'camelRun went idle without an agent.message reply (stop_reason: {0}). '
                'Session {1}.'.format(stop_reason, self.session_id)
            )
        if stop_reason != 'end_turn':
            raise CamelrunError(
                'camelRun turn ended with stop_reason {0}, not end_turn. Session {1}.'.format(
                    stop_reason, self.session_id
                )
            )

        logger.info(
            'camelRun turn finished on session %s (%d characters, %d reply events)',
            self.session_id, len(text), len(messages),
        )
        return TurnResult(
            session_id=self.session_id,
            text=text,
            stop_reason=stop_reason,
            message_ids=[event.id for event in messages],
            idle_event_id=idle.id,
            event_ids=_unique_ids(fresh, user_event_id),
        )


def _unique_ids(events: List, user_event_id: str) -> List[str]:
    ids = [event.id for event in events]
    if user_event_id:
        ids.append(user_event_id)
    return list(dict.fromkeys(ids))


def _text_of(message_event) -> str:
    parts = []
    for block in getattr(message_event, 'content', []) or []:
        if getattr(block, 'type', '') == 'text':
            parts.append(getattr(block, 'text', ''))
    return ''.join(parts)
