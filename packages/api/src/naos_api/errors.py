class DomainError(Exception):
    """A refusal the clients word themselves: the answer carries its code, only the log its text."""

    code = "refused"
    status = 400

    def __init__(self, message: str = "", *, code: str | None = None) -> None:
        super().__init__(message)
        if code is not None:
            self.code = code


class NotFoundError(DomainError):
    code = "not_found"
    status = 404


class InvalidTransitionError(DomainError):
    code = "run_state"
    status = 409


class IdempotencyConflictError(DomainError):
    code = "idempotency_key_reused"
    status = 409


class PolicyError(DomainError):
    code = "policy_invalid"
    status = 422


class RefusalError(PolicyError):
    pass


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


class CheckpointSuspendedError(RefusalError):
    code = "checkpoint_run_suspended"
    status = 409


class SuspendRunError(RefusalError):
    code = "suspend_run_not_started"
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
    code = "policy_name_taken"
    status = 409


class LeaseError(DomainError):
    code = "lease_lost"
    status = 409


class ImageConflictError(DomainError):
    code = "image_conflict"
    status = 409


class ImageBusyError(DomainError):
    code = "image_busy"
    status = 409


class SecretConflictError(DomainError):
    code = "secret_name_taken"
    status = 409


class SecretKeyError(DomainError):
    code = "secret_key_missing"
    status = 503


class SecretBusyError(DomainError):
    code = "secret_busy"
    status = 409


class ServerConflictError(DomainError):
    code = "mcp_server_conflict"
    status = 409


class MergeError(DomainError):
    code = "merge_selection_invalid"
    status = 422


class ProfileConflictError(DomainError):
    code = "profile_name_taken"
    status = 409


class ProfileBusyError(DomainError):
    code = "profile_busy"
    status = 409


class PolicyBusyError(DomainError):
    code = "policy_busy"
    status = 409


class ConsoleFullError(DomainError):
    code = "console_full"
    status = 413


class ContentUnavailableError(DomainError):
    code = "content_unavailable"
    status = 503


class SizeError(DomainError):
    code = "console_size_invalid"
    status = 422


class GrantStateError(RefusalError):
    code = "grant_not_pending"
    status = 409


class GrantRunError(RefusalError):
    code = "grant_run_not_started"
    status = 409
