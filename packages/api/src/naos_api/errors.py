class DomainError(Exception):
    """Base for every error the domain raises instead of an HTTP status."""


class NotFoundError(DomainError):
    """The addressed entity does not exist."""


class InvalidTransitionError(DomainError):
    """The requested lifecycle move is not allowed from the current status."""


class IdempotencyConflictError(DomainError):
    """The idempotency key was reused with a different request body."""


class PolicyError(DomainError):
    """The submitted policy is invalid or does not resolve to a policy."""


class RefusalError(PolicyError):
    """A refusal the web words itself: the answer carries its code, only the log its text."""

    code = "refused"
    status = 422


class SubscriptionHarnessError(RefusalError):
    code = "subscription_needs_claude"


class SubscriptionMountError(RefusalError):
    code = "subscription_token_not_mounted"


class CredentialGrantError(RefusalError):
    code = "secret_granted_to_naos"


class LoginRefusedError(RefusalError):
    code = "login_refused"
    status = 401


class LoginLockedError(RefusalError):
    code = "login_locked"
    status = 429


class PasswordChangeRequiredError(RefusalError):
    code = "password_change_required"
    status = 403


class PasswordWrongError(RefusalError):
    code = "password_wrong"


class PasswordTooShortError(RefusalError):
    code = "password_too_short"


class PasswordUnchangedError(RefusalError):
    code = "password_unchanged"


class FeatureRequiredError(RefusalError):
    code = "feature_required"
    status = 403


class UserNameTakenError(RefusalError):
    code = "user_name_taken"
    status = 409


class GroupNameTakenError(RefusalError):
    code = "group_name_taken"
    status = 409


class LastAdminError(RefusalError):
    code = "last_admin"
    status = 409


class OwnAccountError(RefusalError):
    code = "own_account"
    status = 409


class BuiltinGroupError(RefusalError):
    code = "builtin_group"
    status = 409


class CheckpointRunError(RefusalError):
    code = "checkpoint_run_not_started"
    status = 409


class CheckpointWorkspaceError(RefusalError):
    code = "checkpoint_workspace_read_only"
    status = 409


class CheckpointPolicyError(RefusalError):
    code = "checkpoint_merge_never"
    status = 409


class CheckpointImageError(RefusalError):
    code = "checkpoint_image_cannot_freeze"
    status = 409


class CheckpointOpenError(RefusalError):
    code = "checkpoint_open"
    status = 409


class CheckpointStateError(RefusalError):
    code = "checkpoint_not_waiting"
    status = 409


class DirectConsoleOffError(RefusalError):
    code = "direct_console_off"
    status = 409


class DirectConsoleRunError(RefusalError):
    code = "direct_console_run_not_running"
    status = 409


class PolicyNameError(DomainError):
    """The policy name is taken, or the document is already stored under another name."""


class LeaseError(DomainError):
    """The runner lease is missing, expired, or belongs to another runner."""


class ImageConflictError(DomainError):
    """The image id or digest is already registered with other values."""


class ImageBusyError(DomainError):
    """The image cannot be deleted while a Run that has not ended boots it."""


class SecretConflictError(DomainError):
    """A secret with this name already exists."""


class SecretKeyError(DomainError):
    """No key is configured to encrypt a secret with."""


class SecretBusyError(DomainError):
    """The secret cannot be deleted while something names or holds it."""


class ServerConflictError(DomainError):
    """The MCP server name is taken, or the server is built-in and cannot change."""


class MergeError(DomainError):
    """The merge selection does not fit the collected diff."""


class ProfileConflictError(DomainError):
    """A profile with this name already exists with another spec."""


class ProfileBusyError(DomainError):
    """The profile cannot change while a Run copied from it is active."""


class PolicyBusyError(DomainError):
    """The policy cannot be deleted while a profile or the record of a Run names it."""


class ConsoleFullError(DomainError):
    """The run's console log reached its size limit."""


class ContentUnavailableError(DomainError):
    """The runner holding a Run's changes is not connected, or did not answer in time."""


class SizeError(DomainError):
    """A console size outside what a terminal can be."""
