"""Turn control plane — active-agent registry and interrupt/steer routing.

Every entrypoint that runs turns (serve hub turns, cron job turns, gateway
commands) registers the active agent per session_key here; control frames
(interrupt/steer/approve/clarify) from ANY endpoint route through this
table to the running turn. This used to live in gateway/bot.py (the old
in-process bot); the hub-and-spoke flip moved it to core where the turn
lives.
"""
import logging
import threading

logger = logging.getLogger(__name__)

# session_key → active XiheAgent for interrupt/steer routing. Turn threads
# register/unregister under the lock; control frames read.
_active_agents: dict[str, object] = {}
_active_agents_lock = threading.Lock()


def _active_agent_for(session_key: str):
    with _active_agents_lock:
        return _active_agents.get(session_key)


def register_active_agent(session_key: str, agent) -> None:
    """Declare the agent whose turn is now running for a session. Re-register
    replaces (the caller pops in finally, so a stale entry is the caller's
    leak, not this table's)."""
    with _active_agents_lock:
        _active_agents[str(session_key)] = agent


def unregister_active_agent(session_key: str, agent) -> None:
    """Remove the registration — only when it still points at OUR agent (a
    newer turn may have replaced it)."""
    with _active_agents_lock:
        if _active_agents.get(str(session_key)) is agent:
            _active_agents.pop(str(session_key), None)


def active_agent(session_key: str):
    """The agent whose turn is running for a session (approve/clarify/
    interrupt/steer resolution needs it)."""
    return _active_agent_for(session_key)


def has_active(session_key: str) -> bool:
    return _active_agent_for(session_key) is not None


def interrupt_session(session_key: str) -> bool:
    """Interrupt the active agent turn for a session, if one is running.

    Returns True when an interrupt was delivered; False when no turn was
    active (nothing to stop)."""
    agent = _active_agent_for(session_key)
    if agent is None:
        return False
    try:
        agent.interrupt()
        logger.info("Interrupted active turn for session %s", session_key)
        return True
    except Exception:
        logger.warning("Interrupt failed for session %s", session_key,
                       exc_info=True)
        return False


def steer_session(session_key: str, text: str) -> bool:
    """Inject text into the active turn for a session (the model reads it at
    the next iteration boundary). Returns True when steered; False when no
    turn is active (the caller then typically starts a new one)."""
    agent = _active_agent_for(session_key)
    if agent is None:
        return False
    try:
        agent.steer(text)
        logger.info("Steered active turn for session %s", session_key)
        return True
    except Exception:
        logger.warning("Steer failed for session %s", session_key)
        return False
