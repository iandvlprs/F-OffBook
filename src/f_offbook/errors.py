"""Exceptions and CLI exit codes shared across modules."""

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2
EXIT_USER_ABORT = 3
EXIT_STOP_CONDITION = 4


class FOffBookError(Exception):
    """Base class for expected, reportable errors."""


class ConfigError(FOffBookError):
    """Invalid configuration value or file."""


class NotImplementedYetError(FOffBookError):
    """Command exists in the CLI but its implementation is not written yet."""


class UserAbort(FOffBookError):
    """The user declined or interrupted an operation."""


class StopCondition(FOffBookError):
    """A fail-closed condition (challenge, ambiguity, auth loss...) halted execution."""


class StepFailed(FOffBookError):
    """One step on one profile failed (timeout, odd page); the run goes on to the next target."""


class AuthenticationLost(StopCondition):
    """The session is not (or no longer) signed in."""


class SecurityChallenge(StopCondition):
    """Facebook presented a checkpoint or security prompt; never bypassed."""


class NonEnglishUI(StopCondition):
    """The UI language is not English (or could not be determined)."""


class SelectorDrift(StopCondition):
    """Expected page structure was not found; selectors may be out of date."""


class AccountUnknown(StopCondition):
    """The signed-in account could not be identified."""


class AccountMismatch(StopCondition):
    """The signed-in account differs from the one recorded locally."""


class InvalidProfileUrl(FOffBookError):
    """A URL is not an acceptable canonical Facebook profile URL."""


class SchemaTooNew(FOffBookError):
    """The database schema is newer than this version of the program understands."""


class InstanceLocked(FOffBookError):
    """Another f-offbook run already holds the instance lock."""


class NotTargetable(FOffBookError):
    """The record has no stable identifier and cannot be decided or targeted."""
