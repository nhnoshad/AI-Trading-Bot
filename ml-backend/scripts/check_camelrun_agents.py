"""Camelai camelRun check: one test reply and one follow-up in the same session.

Creates a cloud environment, an agent and a session on camelRun, then sends two
user.messages through the Claude Managed Agents-compatible API. Each turn must
produce an agent.message and go idle with stop_reason end_turn and no error.

Run:
    python scripts/check_camelrun_agents.py

Needs CAMELRUN_API_KEY in ml-backend/.env (or in the environment).
Exit codes: 0 = both turns answered, 1 = camelRun failed, 2 = key missing.
"""

import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from anthropic import APIError

from app.core.config import settings  # noqa: F401  (loads ml-backend/.env)
from app.services.camelrun_agents import (
    CAMELRUN_BASE_URL,
    MANAGED_AGENTS_BETA,
    CamelrunError,
    CamelrunSession,
    get_api_key,
)

FIRST_PROMPT = 'Remember the number 4271. Reply with only the word saved.'
FOLLOW_UP_PROMPT = 'Which number did I ask you to remember? Reply with only the number.'


def show(label, result):
    print('  {0}: {1}'.format(label, result.text))
    print('  {0} stop_reason: {1}'.format(label, result.stop_reason))
    print('  {0} events: {1}'.format(label, ', '.join(result.event_ids)))
    print()


def main() -> int:
    print('=' * 70)
    print('CAMELRUN (CLAUDE MANAGED AGENTS) CHECK')
    print('=' * 70)
    print('  base url : {0}'.format(CAMELRUN_BASE_URL))
    print('  beta     : {0}'.format(MANAGED_AGENTS_BETA))

    if not get_api_key():
        print('\n[!] CAMELRUN_API_KEY is empty.')
        print('    Put your camelRun tenant key (cr_live_...) in ml-backend/.env:')
        print('    CAMELRUN_API_KEY=cr_live_...')
        return 2

    session = CamelrunSession(name='Trading Bot Assistant', turn_timeout=240.0)
    try:
        session.open()
        print('  session  : {0}'.format(session.session_id))
        print('  agent    : {0}'.format(session.agent_id))
        print('  environ. : {0}'.format(session.environment_id))
        print()

        print('TURN 1  {0}'.format(FIRST_PROMPT))
        first = session.ask(FIRST_PROMPT)
        show('reply 1', first)

        print('TURN 2 (same session)  {0}'.format(FOLLOW_UP_PROMPT))
        second = session.ask(FOLLOW_UP_PROMPT)
        show('reply 2', second)

        if second.session_id != first.session_id:
            print('[!] The follow-up went to a different session.')
            return 1
        if '4271' not in second.text:
            print('[!] The follow-up did not remember the first turn.')
            return 1
    except CamelrunError as exc:
        print('\n[!] {0}'.format(exc))
        return 1
    except APIError as exc:
        print('\n[!] camelRun API error: status {0}: {1}'.format(exc.status_code, exc.message))
        return 1

    print('=' * 70)
    print('RESULT: camelRun answered both turns in one session.')
    print('=' * 70)
    return 0


if __name__ == '__main__':
    sys.exit(main())
