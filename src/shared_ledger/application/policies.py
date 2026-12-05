"""Versioned notices for the local experiment, not production agreements."""

from dataclasses import asdict, dataclass

from shared_ledger.domain.errors import DomainError


@dataclass(frozen=True, slots=True)
class Policy:
    version: str
    title: str
    content: str
    format: str = "plain_text"


USER_AGREEMENT = Policy(
    "lab3-terms-1", "实验使用说明", "本服务仅用于课程开发和演示，请只使用虚构数据。"
)
PRIVACY_POLICY = Policy(
    "lab3-privacy-1",
    "实验数据说明",
    "开发库保存账号、会话和账本数据，请勿填写真实个人信息。",
)


@dataclass(frozen=True, slots=True)
class Agreements:
    user_agreement_version: str
    privacy_policy_version: str

    def require_current(self) -> None:
        if (self.user_agreement_version, self.privacy_policy_version) != (
            USER_AGREEMENT.version,
            PRIVACY_POLICY.version,
        ):
            raise DomainError("AGREEMENT_VERSION_CHANGED")


def policy_documents() -> dict:
    return {
        "user_agreement": asdict(USER_AGREEMENT),
        "privacy_policy": asdict(PRIVACY_POLICY),
        "self_service_password_recovery": False,
    }
