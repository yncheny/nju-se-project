"""Request schemas; application commands never accept caller-supplied identity."""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    StringConstraints,
    field_validator,
)

from shared_ledger.application.identity import Registration
from shared_ledger.application.policies import Agreements


def _valid_text(value: str) -> str:
    if "\0" in value:
        raise ValueError("Unsupported text.")
    value.encode("utf-8")
    return value


def _non_blank(value: str) -> str:
    if not value.strip():
        raise ValueError("Value must not be blank.")
    return value


def _valid_secret(value: SecretStr) -> SecretStr:
    value.get_secret_value().encode("utf-8")
    return value


Text = Annotated[str, AfterValidator(_valid_text)]
Username = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_]{3,32}$")]
PolicyVersion = Annotated[Text, Field(min_length=1, max_length=64)]
Password = Annotated[
    SecretStr, Field(min_length=15, max_length=128), AfterValidator(_valid_secret)
]


class InputModel(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)


class AgreementsInput(InputModel):
    accepted: Literal[True]
    user_agreement_version: PolicyVersion
    privacy_policy_version: PolicyVersion

    @field_validator("accepted", mode="before")
    @classmethod
    def _accepted_is_true(cls, raw: object) -> object:
        if raw is not True:
            raise ValueError("Explicit acceptance is required.")
        return raw

    def command(self) -> Agreements:
        return Agreements(self.user_agreement_version, self.privacy_policy_version)


class RegisterInput(InputModel):
    username: Username
    password: Password
    password_confirmation: Password
    nickname: Annotated[Text, Field(min_length=1, max_length=32)] | None = None
    phone: Annotated[str, StringConstraints(pattern=r"^\+?[0-9]{6,20}$")] | None = None
    agreements: AgreementsInput

    @field_validator("nickname", mode="before")
    @classmethod
    def _nickname_is_not_null(cls, raw: object) -> object:
        if raw is None:
            raise ValueError("Omit the nickname to use the default.")
        return raw

    def command(self) -> Registration:
        username = self.username.lower()
        return Registration(
            username=username,
            nickname=self.nickname or username,
            phone=self.phone,
            agreements=self.agreements.command(),
            password=self.password.get_secret_value(),
        )


class LoginInput(InputModel):
    username: Username
    password: Annotated[
        SecretStr, Field(min_length=1, max_length=128), AfterValidator(_valid_secret)
    ]
    agreements: AgreementsInput


LedgerName = Annotated[
    Text, Field(min_length=1, max_length=64), AfterValidator(_non_blank)
]
LedgerDescription = Annotated[Text, Field(max_length=500)]


class LedgerInput(InputModel):
    name: LedgerName
    description: LedgerDescription | None = None


class LedgerListInput(InputModel):
    page: Annotated[int, Field(ge=1, le=9_007_199_254_740_991)] = 1
    page_size: Annotated[int, Field(ge=1, le=100)] = 20
    q: Annotated[Text, Field(max_length=100)] | None = None
    status: Literal["OPEN", "CLOSED"] | None = None
    sort: Annotated[Text, Field(max_length=50)] = "-created_at,-id"


Version = Annotated[int, Field(ge=1, le=9_007_199_254_740_991)]
InvitationStatus = Literal[
    "PENDING_ACCEPTANCE", "PENDING_CONFIRMATION", "COMPLETED", "INVALIDATED"
]
Reason = Annotated[
    Text, Field(min_length=1, max_length=500), AfterValidator(_non_blank)
]


class InvitationInput(InputModel):
    invitee_user_id: UUID


class VersionInput(InputModel):
    expected_version: Version


class LedgerUpdateInput(VersionInput):
    name: LedgerName | None = None
    description: LedgerDescription | None = None


class MemberRoleInput(VersionInput):
    role: Literal["ADMIN", "MEMBER"]


class MembershipExitInput(VersionInput):
    expected_episode_id: UUID


class InvitationDecisionInput(InputModel):
    expected_version: Version
    reason: Reason


class InvitationExitInput(InputModel):
    expected_version: Version
    reason: (
        Annotated[Text, Field(max_length=500), AfterValidator(_non_blank)] | None
    ) = None


class AdminInvitationListInput(InputModel):
    page: Annotated[int, Field(ge=1, le=9_007_199_254_740_991)] = 1
    page_size: Annotated[int, Field(ge=1, le=100)] = 20
    status: InvitationStatus | None = None
    invitee_user_id: UUID | None = None
    sort: Annotated[Text, Field(max_length=50)] = "-created_at,-id"


class ReceivedInvitationListInput(InputModel):
    page: Annotated[int, Field(ge=1, le=9_007_199_254_740_991)] = 1
    page_size: Annotated[int, Field(ge=1, le=100)] = 20
    status: InvitationStatus | None = None
    ledger_id: UUID | None = None
    sort: Annotated[Text, Field(max_length=50)] = "-created_at,-id"


class MemberListInput(InputModel):
    page: Annotated[int, Field(ge=1, le=9_007_199_254_740_991)] = 1
    page_size: Annotated[int, Field(ge=1, le=100)] = 20
    state: Literal["ACTIVE", "EXITED"] | None = "ACTIVE"
    role: Literal["ADMIN", "MEMBER"] | None = None
    q: Annotated[Text, Field(max_length=100)] | None = None
    sort: Annotated[Text, Field(max_length=50)] = "created_at,id"


AmountText = Annotated[Text, Field(min_length=1, max_length=24)]
CategoryCode = Annotated[str, StringConstraints(pattern=r"^[A-Z][A-Z_]{0,31}$")]
EntryType = Literal["EXPENSE", "INCOME"]
SplitMode = Literal["EQUAL", "WEIGHTED", "PERCENTAGE", "AMOUNT"]
RecordStatus = Literal["PENDING_REVIEW", "APPROVED", "REJECTED", "WITHDRAWN", "VOIDED"]
ConfirmationStatus = Literal["NOT_REQUIRED", "REQUIRED", "CONFIRMED"]
MemberRelation = Literal["SUBMITTER", "PAYER", "PARTICIPANT", "ANY"]


class SplitMemberInput(InputModel):
    user_id: UUID
    weight: Annotated[Text, Field(max_length=32)] | None = None
    percent: Annotated[Text, Field(max_length=32)] | None = None
    amount: Annotated[Text, Field(max_length=24)] | None = None

    def value_for(self, mode: str) -> str | None:
        present = {
            name: value
            for name, value in (
                ("weight", self.weight),
                ("percent", self.percent),
                ("amount", self.amount),
            )
            if value is not None
        }
        if mode == "EQUAL":
            if present:
                raise ValueError("EQUAL members only take a user_id.")
            return None
        field = {"WEIGHTED": "weight", "PERCENTAGE": "percent", "AMOUNT": "amount"}[
            mode
        ]
        if set(present) != {field}:
            raise ValueError(f"{mode} members require only {field}.")
        return present[field]


class SplitInput(InputModel):
    mode: SplitMode
    members: Annotated[list[SplitMemberInput], Field(min_length=1, max_length=200)]


class RecordInput(InputModel):
    entry_type: EntryType
    amount: AmountText
    category_code: CategoryCode
    occurred_at: AwareDatetime
    note: Annotated[Text, Field(max_length=1000)] | None = None
    split: SplitInput | None = None


class RecordEditInput(InputModel):
    expected_version: Version
    amount: AmountText | None = None
    entry_type: EntryType | None = None
    category_code: CategoryCode | None = None
    occurred_at: AwareDatetime | None = None
    note: Annotated[Text, Field(max_length=1000)] | None = None
    target_amount: AmountText | None = None
    correction_reason: Reason | None = None
    expected_root_version: Version | None = None
    expected_adjustment_version: Version | None = None


class RecordReviewInput(InputModel):
    expected_version: Version
    expected_content_version: Version
    decision: Literal["APPROVE", "REJECT"]
    reason: (
        Annotated[Text, Field(max_length=500), AfterValidator(_non_blank)] | None
    ) = None


class RecordConfirmInput(InputModel):
    expected_version: Version
    expected_content_version: Version


class RecordVoidInput(InputModel):
    expected_version: Version
    reason: Reason


class RecordListInput(InputModel):
    page: Annotated[int, Field(ge=1, le=9_007_199_254_740_991)] = 1
    page_size: Annotated[int, Field(ge=1, le=100)] = 20
    kind: Literal["ORDINARY", "CORRECTION"] | None = None
    entry_type: EntryType | None = None
    status: RecordStatus | None = None
    confirmation_status: ConfirmationStatus | None = None
    category_code: CategoryCode | None = None
    root_record_id: UUID | None = None
    member_user_id: UUID | None = None
    member_relation: MemberRelation = "ANY"
    occurred_from: AwareDatetime | None = None
    occurred_before: AwareDatetime | None = None
    amount_min: AmountText | None = None
    amount_max: AmountText | None = None
    q: Annotated[Text, Field(max_length=100)] | None = None
    sort: Annotated[Text, Field(max_length=50)] = "-occurred_at,-id"


class SplitPreviewInput(InputModel):
    amount: AmountText
    split: SplitInput


class CorrectionInput(InputModel):
    expected_root_version: Version
    expected_adjustment_version: Version
    target_amount: AmountText
    correction_reason: Reason


class ResubmitInput(InputModel):
    expected_version: Version
    entry_type: EntryType | None = None
    amount: AmountText | None = None
    category_code: CategoryCode | None = None
    occurred_at: AwareDatetime | None = None
    note: Annotated[Text, Field(max_length=1000)] | None = None
    split: SplitInput | None = None
    target_amount: AmountText | None = None
    correction_reason: Reason | None = None
    expected_root_version: Version | None = None
    expected_adjustment_version: Version | None = None


ZeroBasedVersion = Annotated[int, Field(ge=0, le=9_007_199_254_740_991)]
SettlementStatus = Literal[
    "PENDING_PAYMENT", "PENDING_RECEIPT", "COMPLETED", "CANCELLED"
]
RequestStatus = Literal["PENDING", "APPROVED", "REJECTED", "CLOSED"]
RequestKind = Literal["CANCEL_SETTLEMENT", "REVOKE_PAYMENT_MARK"]


class SourceBasisInput(InputModel):
    expected_root_version: Version
    expected_adjustment_version: Version
    expected_settlement_version: ZeroBasedVersion


class SettlementActionInput(InputModel):
    expected_version: Version


class ReceiptConfirmationInput(InputModel):
    expected_version: Version
    expected_payment_round: ZeroBasedVersion


class NotReceivedInput(ReceiptConfirmationInput):
    reason: Reason


class SettlementRequestInput(InputModel):
    reason: Reason


class SettlementDecisionInput(InputModel):
    expected_request_version: Version
    expected_settlement_version: Version
    approve: bool
    reason: Reason | None = None


class SettlementNoteInput(InputModel):
    expected_version: Version
    reason: Reason


class SettlementListInput(InputModel):
    page: Annotated[int, Field(ge=1, le=9_007_199_254_740_991)] = 1
    page_size: Annotated[int, Field(ge=1, le=100)] = 20
    status: SettlementStatus | None = None
    root_record_id: UUID | None = None
    sort: Annotated[Text, Field(max_length=50)] = "-created_at,-id"


class SettlementRequestListInput(InputModel):
    page: Annotated[int, Field(ge=1, le=9_007_199_254_740_991)] = 1
    page_size: Annotated[int, Field(ge=1, le=100)] = 20
    status: RequestStatus | None = None
    kind: RequestKind | None = None
    settlement_id: UUID | None = None
    sort: Annotated[Text, Field(max_length=50)] = "-created_at,-id"


class BudgetInput(InputModel):
    category_code: CategoryCode | None = None
    start_at: AwareDatetime
    end_at: AwareDatetime
    limit_amount: AmountText


class BudgetUpdateInput(VersionInput):
    limit_amount: AmountText


class BudgetListInput(InputModel):
    page: Annotated[int, Field(ge=1, le=9_007_199_254_740_991)] = 1
    page_size: Annotated[int, Field(ge=1, le=100)] = 20
    enabled: bool | None = None
    scope: Literal["LEDGER", "CATEGORY"] | None = None
    category_code: CategoryCode | None = None
    period_phase: Literal["NOT_STARTED", "CURRENT", "ENDED"] | None = None
    start_at: AwareDatetime | None = None
    end_at: AwareDatetime | None = None
    sort: Annotated[Text, Field(max_length=50)] = "-start_at,-id"


class BudgetAlertInput(InputModel):
    page: Annotated[int, Field(ge=1, le=9_007_199_254_740_991)] = 1
    page_size: Annotated[int, Field(ge=1, le=100)] = 20
    budget_id: UUID | None = None
    threshold: Literal["REACHED_80", "EXCEEDED_100"] | None = None
    sort: Annotated[Text, Field(max_length=50)] = "-last_event_at,-budget_id"


class StatisticsQueryInput(InputModel):
    start_at: AwareDatetime
    end_at: AwareDatetime


class StatisticsListInput(StatisticsQueryInput):
    page: Annotated[int, Field(ge=1, le=9_007_199_254_740_991)] = 1
    page_size: Annotated[int, Field(ge=1, le=100)] = 20


class CategoryStatisticsInput(StatisticsListInput):
    entry_type: EntryType | None = None
    sort: Annotated[Text, Field(max_length=50)] = "category_code"


class MemberStatisticsInput(StatisticsListInput):
    user_id: UUID | None = None
    sort: Annotated[Text, Field(max_length=50)] = "user_id"


class TimeSeriesInput(StatisticsListInput):
    bucket: Literal["DAY", "MONTH"] = "DAY"
    sort: Literal["start_at", "-start_at"] = "start_at"
