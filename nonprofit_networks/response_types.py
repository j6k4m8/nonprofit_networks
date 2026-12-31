"""
Pydantic models of an IRS Form 990-series e-file return, as xmltodict parses it.

    filing = FullFiling(**xmltodict.parse(xml_text))

Only the elements the library reads are declared. Every other element stays
reachable under its own name, as xmltodict gave it: a dict, a list or text.

- Nearly every element is optional, because the IRS schema makes it so. Only
  what identifies the return is required: the filer's EIN and name, the tax
  year, the tax period's end, and the form the header says was filed.
- An amount, declared or not, is a float, or None when it is blank or absent.
  One that is not a finite number is a validation error.
- A group that can repeat is always a list, however many there are. A blank
  one (`<RecipientTable/>`) reports nothing and is left out.
- An attribute on a value is kept next to it: `<PersonNm
  referenceDocumentId="X1">` gives `PersonNm` and
  `PersonNm@referenceDocumentId` (read the latter with `getattr`).
"""

import math
from functools import lru_cache
from typing import (
    Annotated,
    Any,
    Dict,
    List,
    Optional,
    TypeVar,
    Union,
    get_args,
    get_origin,
)

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)

# What the IRS prints in the public copy of Schedule B in place of a
# contributor's name, address and amount
REDACTED = "RESTRICTED"

# ReturnHeader.ReturnTypeCd -> the element in ReturnData that holds that form
MAIN_FORMS = {
    "990": "IRS990",
    "990EZ": "IRS990EZ",
    "990PF": "IRS990PF",
    "990T": "IRS990T",
}


def convert_amount_to_float(v):
    """An amount as a float; None when absent or blank; ValueError if not a number."""
    if v is None:
        return None
    if isinstance(v, str):
        v = v.strip()
        if not v:
            return None
    try:
        # float() reads "1_000" as 1000
        if isinstance(v, bool) or (isinstance(v, str) and "_" in v):
            raise ValueError
        amount = float(v)
    except (ValueError, TypeError, OverflowError):
        raise ValueError(f"not an amount: {v!r}") from None
    if not math.isfinite(amount):
        raise ValueError(f"not a finite amount: {v!r}")
    return amount


def _as_list(v):
    """xmltodict gives a dict for one repeated element and a list for several."""
    if v is None:
        return []
    return [item for item in (v if isinstance(v, list) else [v]) if item is not None]


def _is_amount_name(name: str) -> bool:
    return name.endswith(("Amt", "Amount"))


def _undeclared_amount(name: str, v):
    if v == REDACTED:
        return None
    try:
        return convert_amount_to_float(v)
    except ValueError as e:
        raise ValueError(f"{name}: {e}") from None


def _split_attributes(name: str, v):
    """
    {"@attr": x, "#text": y}, xmltodict's form of a value carrying attributes,
    as (y, {"name@attr": x}). Any other value comes back as it is.
    """
    if not isinstance(v, dict) or not all(k == "#text" or k.startswith("@") for k in v):
        return v, {}
    attributes = {f"{name}{k}": x for k, x in v.items() if k != "#text"}
    return v.get("#text"), attributes


def _convert_undeclared(name: str, v) -> dict:
    """An undeclared element, with every amount in it as a float, at any depth."""
    if _is_amount_name(name):
        if isinstance(v, list):
            return {name: [_undeclared_amount(name, item) for item in v]}
        v, attributes = _split_attributes(name, v)
        converted = {name: _undeclared_amount(name, v)}
        for key, x in attributes.items():
            converted.update(_convert_undeclared(key, x))
        return converted
    if isinstance(v, list):
        return {name: [_convert_undeclared(name, item)[name] for item in v]}
    if isinstance(v, dict):
        group: dict = {}
        for key, x in v.items():
            group.update(_convert_undeclared(key, x))
        return {name: group}
    return {name: v}


@lru_cache(maxsize=None)
def _field_kinds(cls) -> Dict[str, str]:
    """XML name of each declared field -> "value", "group" (a model) or "raw" (a dict)."""

    def kinds(annotation):
        if get_origin(annotation) is dict:
            return {"raw"}
        if isinstance(annotation, type) and issubclass(annotation, BaseModel):
            return {"group"}
        return {kind for arg in get_args(annotation) for kind in kinds(arg)}

    names = {}
    for name, field in cls.model_fields.items():
        found = kinds(field.annotation)
        names[field.alias or name] = (
            "raw" if "raw" in found else "group" if found else "value"
        )
    return names


class XmlGroup_(BaseModel):
    """Base of every model here: one XML element that has child elements."""

    model_config = ConfigDict(extra="allow")

    @model_validator(mode="before")
    @classmethod
    def _tidy_xmltodict(cls, data):
        if not isinstance(data, dict):
            return data
        kinds = _field_kinds(cls)
        tidy: dict = {}
        for name, v in data.items():
            kind = kinds.get(name)
            if kind == "group":
                tidy[name] = v
            elif kind == "value":
                v, attributes = _split_attributes(name, v)
                tidy[name] = v
                for key, x in attributes.items():
                    tidy.update(_convert_undeclared(key, x))
            else:
                tidy.update(_convert_undeclared(name, v))
        return tidy


def _without_prefix(v, prefix: str):
    """Element and attribute names without a namespace prefix ("irs:"), at any depth."""
    if isinstance(v, list):
        return [_without_prefix(item, prefix) for item in v]
    if not isinstance(v, dict):
        return v
    return {
        ("@" + k[1:].removeprefix(prefix) if k[0] == "@" else k.removeprefix(prefix)): (
            _without_prefix(x, prefix)
        )
        for k, x in v.items()
    }


def without_namespace_prefix(doc: dict) -> dict:
    """
    A parsed return with plain element names. A few returns are filed with a
    prefix on every one (<irs:Return>); any other comes back as it is.
    """
    if "Return" not in doc:
        for name in doc:
            prefix, colon, local = name.partition(":")
            if colon and local == "Return":
                return _without_prefix(doc, prefix + colon)
    return doc


T = TypeVar("T")

Amount = Annotated[Optional[float], BeforeValidator(convert_amount_to_float)]
# A grant row's cash column is left blank when the grant was entirely non-cash
CashAmount = Annotated[
    float, BeforeValidator(lambda v: convert_amount_to_float(v) or 0.0)
]
OneOrMany = Annotated[List[T], BeforeValidator(_as_list)]


class Address_(XmlGroup_):
    AddressLine1Txt: Optional[str] = None
    AddressLine2Txt: Optional[str] = None
    CityNm: Optional[str] = None
    StateAbbreviationCd: Optional[str] = None
    ZIPCd: Optional[str] = None


class ForeignAddress_(XmlGroup_):
    AddressLine1Txt: Optional[str] = None
    AddressLine2Txt: Optional[str] = None
    CityNm: Optional[str] = None
    ProvinceOrStateNm: Optional[str] = None
    CountryCd: Optional[str] = None
    ForeignPostalCd: Optional[str] = None


class BusinessName_(XmlGroup_):
    BusinessNameLine1Txt: Optional[str] = None
    BusinessNameLine2Txt: Optional[str] = None

    def get_name(self) -> Optional[str]:
        """Both lines, joined with one space; None when both are blank."""
        lines = (self.BusinessNameLine1Txt, self.BusinessNameLine2Txt)
        return " ".join(line.strip() for line in lines if line and line.strip()) or None


class PreparerFirmName_(BusinessName_):
    pass


class PreparerFirmGrp_(XmlGroup_):
    PreparerFirmEIN: Optional[str] = None
    PreparerFirmName: Optional[PreparerFirmName_] = None
    PreparerUSAddress: Optional[Address_] = None
    PreparerForeignAddress: Optional[ForeignAddress_] = None


class FilerName_(BusinessName_):
    BusinessNameLine1Txt: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1)
    ]


class Filer_(XmlGroup_):
    EIN: Annotated[str, StringConstraints(strip_whitespace=True, pattern=r"^[0-9]{9}$")]
    BusinessName: FilerName_
    BusinessNameControlTxt: Optional[str] = None
    USAddress: Optional[Address_] = None
    ForeignAddress: Optional[ForeignAddress_] = None


class BusinessOfficerGrp_(XmlGroup_):
    PersonNm: Optional[str] = None
    PersonTitleTxt: Optional[str] = None
    SignatureDt: Optional[str] = None
    DiscussWithPaidPreparerInd: Optional[str] = None
    PhoneNum: Optional[str] = None


class PersonFullName_(XmlGroup_):
    PersonFirstNm: Optional[str] = None
    PersonLastNm: Optional[str] = None


class SigningOfficerGrp_(XmlGroup_):
    PersonFullName: Optional[PersonFullName_] = None
    SSN: Optional[str] = None


class PreparerPersonGrp_(XmlGroup_):
    PreparerPersonNm: Optional[str] = None
    PTIN: Optional[str] = None
    PhoneNum: Optional[str] = None
    PreparationDt: Optional[str] = None


class TrustedCustomerGrp_(XmlGroup_):
    TrustedCustomerCd: Optional[str] = None
    AuthenticationAssuranceLevelCd: Optional[str] = None
    IdentityAssuranceLevelCd: Optional[str] = None


class AdditionalFilerInformation_(XmlGroup_):
    TrustedCustomerGrp: Optional[TrustedCustomerGrp_] = None


class ReturnHeader_(XmlGroup_):
    binaryAttachmentCnt: Optional[str] = Field(None, alias="@binaryAttachmentCnt")
    ReturnTs: Optional[str] = None
    TaxPeriodEndDt: Annotated[
        str,
        StringConstraints(
            strip_whitespace=True, pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$"
        ),
    ]
    # Self-prepared returns have neither preparer group
    PreparerFirmGrp: Optional[PreparerFirmGrp_] = None
    ReturnTypeCd: str
    TaxPeriodBeginDt: Optional[str] = None
    Filer: Filer_
    BusinessOfficerGrp: Optional[BusinessOfficerGrp_] = None
    SigningOfficerGrp: Optional[SigningOfficerGrp_] = None
    IRSResponsiblePrtyInfoCurrInd: Optional[str] = None
    PreparerPersonGrp: Optional[PreparerPersonGrp_] = None
    AdditionalFilerInformation: Optional[AdditionalFilerInformation_] = None
    TaxYr: Annotated[
        str, StringConstraints(strip_whitespace=True, pattern=r"^[0-9]{4}$")
    ]
    BuildTS: Optional[str] = None


class Organization501IndicatorGrp_(XmlGroup_):
    Organization501Ind: Optional[str] = None
    Organization501cTypeTxt: Optional[str] = None


class BooksInCareOfDetail_(XmlGroup_):
    # One or the other: the books can be kept by a person or an organization
    PersonNm: Optional[str] = None
    BusinessName: Optional[BusinessName_] = None
    USAddress: Optional[Address_] = None
    ForeignAddress: Optional[ForeignAddress_] = None
    PhoneNum: Optional[str] = None


class Post2017NOLCarryoverGrp_(XmlGroup_):
    PrincipalBusinessActivityCd: Optional[str] = None
    AvlblPost2017NOLCarryoverAmt: Amount = None


class IRS990T_(XmlGroup_):
    documentId: Optional[str] = Field(None, alias="@documentId")
    Organization501IndicatorGrp: Optional[Organization501IndicatorGrp_] = None
    BookValueAssetsEOYAmt: Amount = None
    OrgStateCollegeUniversityInd: Optional[str] = None
    Form990TScheduleAAttachedCnt: Optional[str] = None
    SubsidiaryCorporationInd: Optional[str] = None
    BooksInCareOfDetail: Optional[BooksInCareOfDetail_] = None
    TotalUBTIComputedAmt: Amount = None
    CharitableContributionsDedAmt: Amount = None
    NetOperatingLossDeductionAmt: Amount = None
    SpecificDeductionAmt: Amount = None
    TotalDeductionAmt: Amount = None
    TotalUBTIAmt: Amount = None
    TaxableCorporationAmt: Amount = None
    TotalTaxComputationAmt: Amount = None
    TaxLessCreditsAmt: Amount = None
    TotalTaxAmt: Amount = None
    PaidTaxLiabilityAmt: Amount = None
    ForeignAccountsQuestionInd: Optional[str] = None
    ForeignTrustQuestionInd: Optional[str] = None
    AvlblPre2018NOLCarryoverAmt: Amount = None
    Post2017NOLCarryoverGrp: OneOrMany[Post2017NOLCarryoverGrp_] = []
    ChangeInMethodOfAccountingInd: Optional[str] = None


class RentIncomePropertyGrp_(XmlGroup_):
    USAddress: Optional[Address_] = None
    RentPersonalPropertyAmt: Amount = None
    RentRealPersonalPropertyAmt: Amount = None
    TotalRentsByPropertyAmt: Amount = None
    DeductionsConnectedRentIncmAmt: Amount = None


class IRS990TScheduleA_(XmlGroup_):
    documentId: Optional[str] = Field(None, alias="@documentId")
    PrincipalBusinessActivityCd: Optional[str] = None
    SequenceReferenceNum: Optional[str] = None
    SequenceTotalNum: Optional[str] = None
    TradeOrBusinessDesc: Optional[str] = None
    OtherIncomeAmt: Amount = None
    TotUnrltTrdBusIncmAmt: Amount = None
    TotUnrltTrdBusIncmExpnssAmt: Amount = None
    TotNetUnrltTrdBusIncmAmt: Amount = None
    SalariesAndWagesAmt: Amount = None
    EmployeeBenefitProgramAmt: Amount = None
    OtherDeductionsAmt: Amount = None
    TotalDeductionsAmt: Amount = None
    UBIBeforeNOLDedAmt: Amount = None
    NetOperatingLossDeductionAmt: Amount = None
    UnrelatedBusinessTaxblIncmAmt: Amount = None
    TotalRentIncomeAmt: Amount = None
    TotalRentDeductionsAmt: Amount = None
    TotalGrossDebtFinancedIncmAmt: Amount = None
    TotalAllocableDeductionsAmt: Amount = None
    TotalDividendsReceivedDedAmt: Amount = None
    TotalCtrlOrgPymtGrossIncmAmt: Amount = None
    TotalCtrlOrgDeductionAmt: Amount = None
    TotalInvestmentIncomeAmt: Amount = None
    TotalDeductionSetAsidesAmt: Amount = None
    TotalGrossAdvertisingIncomeAmt: Amount = None
    TotalDirectAdvertisingCostAmt: Amount = None
    TotExcessReadershipCostsDedAmt: Amount = None
    TotalUnrelatedBusinessCompAmt: Amount = None
    RentIncomePropertyGrp: OneOrMany[RentIncomePropertyGrp_] = []


class Form990PartVIISectionAGrp_(XmlGroup_):
    # A trustee can be an organization: then BusinessName is filed, not PersonNm
    PersonNm: Optional[str] = None
    BusinessName: Optional[BusinessName_] = None
    TitleTxt: Optional[str] = None
    AverageHoursPerWeekRt: Amount = None
    AverageHoursPerWeekRltdOrgRt: Amount = None
    IndividualTrusteeOrDirectorInd: Optional[str] = None
    InstitutionalTrusteeInd: Optional[str] = None
    OfficerInd: Optional[str] = None
    KeyEmployeeInd: Optional[str] = None
    HighestCompensatedEmployeeInd: Optional[str] = None
    FormerOfcrDirectorTrusteeInd: Optional[str] = None
    ReportableCompFromOrgAmt: Amount = None
    ReportableCompFromRltdOrgAmt: Amount = None
    OtherCompensationAmt: Amount = None

    def get_name(self) -> Optional[str]:
        """The person's name, or the organization's when a trustee is one."""
        if self.PersonNm:
            return self.PersonNm
        return self.BusinessName.get_name() if self.BusinessName else None


class OfficerDirectorTrusteeEmplGrp_(Form990PartVIISectionAGrp_):
    """
    A Form 990-EZ or 990-PF compensation row, readable like a Form 990 one.

    Those forms have no column for pay from related organizations and no role
    boxes. Benefits and the expense account or other allowances are separate
    columns there; OtherCompensationAmt is their sum.
    """

    AverageHrsPerWkDevotedToPosRt: Amount = None
    CompensationAmt: Amount = None
    EmployeeBenefitProgramAmt: Amount = None
    ExpenseAccountOtherAllwncAmt: Amount = None
    # The two columns' names in the highest-paid employees table
    EmployeeBenefitsAmt: Amount = None
    ExpenseAccountAmt: Amount = None
    USAddress: Optional[Address_] = None
    ForeignAddress: Optional[ForeignAddress_] = None

    @model_validator(mode="after")
    def _fill_form_990_names(self):
        if self.AverageHoursPerWeekRt is None:
            self.AverageHoursPerWeekRt = self.AverageHrsPerWkDevotedToPosRt
        if self.ReportableCompFromOrgAmt is None:
            self.ReportableCompFromOrgAmt = self.CompensationAmt
        if self.OtherCompensationAmt is None:
            other = [
                amount
                for amount in (
                    self.EmployeeBenefitProgramAmt,
                    self.ExpenseAccountOtherAllwncAmt,
                    self.EmployeeBenefitsAmt,
                    self.ExpenseAccountAmt,
                )
                if amount is not None
            ]
            self.OtherCompensationAmt = sum(other) if other else None
        return self


class CompensationHighestPaidEmplGrp_(OfficerDirectorTrusteeEmplGrp_):
    """A row of the Form 990-EZ or 990-PF table of five highest-paid employees."""

    HighestCompensatedEmployeeInd: Optional[str] = "X"


class ContractorName_(XmlGroup_):
    PersonNm: Optional[str] = None
    BusinessName: Optional[BusinessName_] = None


class ContractorCompensationGrp_(XmlGroup_):
    # {"BusinessName": {...}} or {"PersonNm": "..."}
    ContractorName: Optional[Dict[str, Any]] = None
    ContractorAddress: Optional[Dict[str, Any]] = None
    ServicesDesc: Optional[str] = None
    CompensationAmt: Amount = None

    def get_contractor_name(self) -> Optional[str]:
        """The business's name, its lines joined with a space, or the person's."""
        name = ContractorName_(**self.ContractorName or {})
        return (name.BusinessName and name.BusinessName.get_name()) or name.PersonNm


class CompensationOfHghstPdCntrctGrp_(ContractorCompensationGrp_):
    """A Form 990-EZ or 990-PF contractor row, readable like a Form 990 one."""

    PersonNm: Optional[str] = None
    BusinessName: Optional[BusinessName_] = None
    USAddress: Optional[Address_] = None
    ForeignAddress: Optional[ForeignAddress_] = None
    ServiceTypeTxt: Optional[str] = None

    @model_validator(mode="after")
    def _fill_form_990_names(self):
        def gather(*names):
            found = {name: getattr(self, name) for name in names}
            return {
                name: v.model_dump(exclude_none=True) if isinstance(v, BaseModel) else v
                for name, v in found.items()
                if v is not None
            } or None

        if self.ContractorName is None:
            self.ContractorName = gather("BusinessName", "PersonNm")
        if self.ContractorAddress is None:
            self.ContractorAddress = gather("USAddress", "ForeignAddress")
        if self.ServicesDesc is None:
            self.ServicesDesc = self.ServiceTypeTxt
        return self


class ProgramServiceRevenueGrp_(XmlGroup_):
    Desc: Optional[str] = None
    BusinessCd: Optional[str] = None
    TotalRevenueColumnAmt: Amount = None
    RelatedOrExemptFuncIncomeAmt: Amount = None


class IRS990_(XmlGroup_):
    documentId: Optional[str] = Field(None, alias="@documentId")
    PrincipalOfficerNm: Optional[str] = None
    PrincipalOfcrBusinessName: Optional[BusinessName_] = None
    USAddress: Optional[Address_] = None
    ForeignAddress: Optional[ForeignAddress_] = None
    GrossReceiptsAmt: Amount = None
    Organization501c3Ind: Optional[str] = None
    # The subsection is an attribute: {"@organization501cTypeTxt": "4", "#text": "X"}
    Organization501cInd: Optional[Union[Dict[str, Any], str]] = None
    WebsiteAddressTxt: Optional[str] = None
    TypeOfOrganizationCorpInd: Optional[str] = None
    TypeOfOrganizationTrustInd: Optional[str] = None
    FormationYr: Optional[str] = None
    LegalDomicileStateCd: Optional[str] = None
    ActivityOrMissionDesc: Optional[str] = None
    VotingMembersGoverningBodyCnt: Optional[str] = None
    VotingMembersIndependentCnt: Optional[str] = None
    TotalEmployeeCnt: Optional[str] = None
    TotalVolunteersCnt: Optional[str] = None
    CYContributionsGrantsAmt: Amount = None
    CYProgramServiceRevenueAmt: Amount = None
    CYInvestmentIncomeAmt: Amount = None
    CYOtherRevenueAmt: Amount = None
    CYTotalRevenueAmt: Amount = None
    CYGrantsAndSimilarPaidAmt: Amount = None
    CYSalariesCompEmpBnftPaidAmt: Amount = None
    CYTotalFundraisingExpenseAmt: Amount = None
    CYOtherExpensesAmt: Amount = None
    CYTotalExpensesAmt: Amount = None
    CYRevenuesLessExpensesAmt: Amount = None
    TotalAssetsEOYAmt: Amount = None
    TotalLiabilitiesEOYAmt: Amount = None
    NetAssetsOrFundBalancesEOYAmt: Amount = None
    Form990PartVIISectionAGrp: OneOrMany[Form990PartVIISectionAGrp_] = []
    ContractorCompensationGrp: OneOrMany[ContractorCompensationGrp_] = []
    ProgramServiceRevenueGrp: OneOrMany[ProgramServiceRevenueGrp_] = []


class NetAssetsOrFundBalancesGrp_(XmlGroup_):
    BOYAmt: Amount = None
    EOYAmt: Amount = None


class IRS990EZ_(XmlGroup_):
    documentId: Optional[str] = Field(None, alias="@documentId")
    GrossReceiptsAmt: Amount = None
    ContributionsGiftsGrantsEtcAmt: Amount = None
    TotalRevenueAmt: Amount = None
    GrantsAndSimilarAmountsPaidAmt: Amount = None
    TotalExpensesAmt: Amount = None
    NetAssetsOrFundBalancesEOYAmt: Amount = None
    NetAssetsOrFundBalancesGrp: Optional[NetAssetsOrFundBalancesGrp_] = None
    PrimaryExemptPurposeTxt: Optional[str] = None
    OfficerDirectorTrusteeEmplGrp: OneOrMany[OfficerDirectorTrusteeEmplGrp_] = []
    CompensationHighestPaidEmplGrp: OneOrMany[CompensationHighestPaidEmplGrp_] = []
    CompensationOfHghstPdCntrctGrp: OneOrMany[CompensationOfHghstPdCntrctGrp_] = []


class IRS990ScheduleA_(XmlGroup_):
    documentId: Optional[str] = Field(None, alias="@documentId")
    SchoolInd: Optional[str] = None


class IRS990ScheduleD_(XmlGroup_):
    documentId: Optional[str] = Field(None, alias="@documentId")
    LandGrp: Optional[Dict[str, Any]] = None
    BuildingsGrp: Optional[Dict[str, Any]] = None
    EquipmentGrp: Optional[Dict[str, Any]] = None
    TotalBookValueLandBuildingsAmt: Amount = None


class IRS990ScheduleJ_(XmlGroup_):
    documentId: Optional[str] = Field(None, alias="@documentId")
    CompensationCommitteeInd: Optional[str] = None
    SeverancePaymentInd: Optional[str] = None
    SupplementalNonqualRtrPlanInd: Optional[str] = None


class DisregardedEntityName_(BusinessName_):
    pass


class DirectControllingEntityName_(BusinessName_):
    pass


class DisregardedEntitiesGrp_(XmlGroup_):
    DisregardedEntityName: Optional[DisregardedEntityName_] = None
    USAddress: Optional[Address_] = None
    ForeignAddress: Optional[ForeignAddress_] = None
    EIN: Optional[str] = None
    PrimaryActivitiesTxt: Optional[str] = None
    LegalDomicileStateCd: Optional[str] = None
    DirectControllingEntityName: Optional[DirectControllingEntityName_] = None


class IdRelatedTaxExemptOrgGrp_(XmlGroup_):
    # The related organization's name, despite the element's name
    DisregardedEntityName: Optional[DisregardedEntityName_] = None
    USAddress: Optional[Address_] = None
    ForeignAddress: Optional[ForeignAddress_] = None
    EIN: Optional[str] = None
    PrimaryActivitiesTxt: Optional[str] = None
    LegalDomicileStateCd: Optional[str] = None
    ExemptCodeSectionTxt: Optional[str] = None
    PublicCharityStatusTxt: Optional[str] = None
    DirectControllingEntityName: Optional[DirectControllingEntityName_] = None
    ControlledOrganizationInd: Optional[str] = None


class RelationshipScheduleDetail_(IdRelatedTaxExemptOrgGrp_):
    """A Form 990-PF related-organization row, readable like a Schedule R one."""

    OrganizationBusinessName: Optional[DisregardedEntityName_] = None
    OrganizationTypeDesc: Optional[str] = None
    RelationshipDescriptionTxt: Optional[str] = None

    @model_validator(mode="after")
    def _fill_schedule_r_names(self):
        if self.DisregardedEntityName is None:
            self.DisregardedEntityName = self.OrganizationBusinessName
        if self.ExemptCodeSectionTxt is None:
            self.ExemptCodeSectionTxt = self.OrganizationTypeDesc
        return self


class OtherOrganizationName_(BusinessName_):
    pass


class TransactionsRelatedOrgGrp_(XmlGroup_):
    OtherOrganizationName: Optional[OtherOrganizationName_] = None
    TransactionTypeTxt: Optional[str] = None
    InvolvedAmt: Amount = None
    MethodOfAmountDeterminationTxt: Optional[str] = None


class TransferScheduleDetail_(TransactionsRelatedOrgGrp_):
    """
    A Form 990-PF transaction row, readable like a Schedule R one.

    TransactionTypeTxt is the filer's description here; on Schedule R it is a
    letter code.
    """

    LineNumberTxt: Optional[str] = None
    NoncharitableExemptOrgName: Optional[OtherOrganizationName_] = None
    TransfersTransAndShrArrngmDesc: Optional[str] = None

    @model_validator(mode="after")
    def _fill_schedule_r_names(self):
        if self.OtherOrganizationName is None:
            self.OtherOrganizationName = self.NoncharitableExemptOrgName
        if self.TransactionTypeTxt is None:
            self.TransactionTypeTxt = self.TransfersTransAndShrArrngmDesc
        return self


class IRS990ScheduleR_(XmlGroup_):
    documentId: Optional[str] = Field(None, alias="@documentId")
    IdDisregardedEntitiesGrp: OneOrMany[DisregardedEntitiesGrp_] = []
    IdRelatedTaxExemptOrgGrp: OneOrMany[IdRelatedTaxExemptOrgGrp_] = []
    ReceiptOfIntAnntsRntsRyltsInd: Optional[str] = None
    GiftGrntOrCapContriToOthOrgInd: Optional[str] = None
    GiftGrntCapContriFromOthOrgInd: Optional[str] = None
    LoansOrGuaranteesToOtherOrgInd: Optional[str] = None
    LoansOrGuaranteesFromOthOrgInd: Optional[str] = None
    DivRelatedOrganizationInd: Optional[str] = None
    AssetSaleToOtherOrgInd: Optional[str] = None
    AssetPurchaseFromOtherOrgInd: Optional[str] = None
    AssetExchangeInd: Optional[str] = None
    RentalOfFacilitiesToOthOrgInd: Optional[str] = None
    RentalOfFcltsFromOthOrgInd: Optional[str] = None
    PerformOfServicesForOthOrgInd: Optional[str] = None
    PerformOfServicesByOtherOrgInd: Optional[str] = None
    SharingOfFacilitiesInd: Optional[str] = None
    PaidEmployeesSharingInd: Optional[str] = None
    ReimbursementPaidToOtherOrgInd: Optional[str] = None
    ReimbursementPaidByOtherOrgInd: Optional[str] = None
    TransferToOtherOrgInd: Optional[str] = None
    TransferFromOtherOrgInd: Optional[str] = None
    TransactionsRelatedOrgGrp: OneOrMany[TransactionsRelatedOrgGrp_] = []

    def get_related_tax_exempt_orgs(self):
        """
        Get a list of related tax exempt orgs from Schedule R Part II.

        See IdRelatedTaxExemptOrgGrp

        Returns:
            List[IdRelatedTaxExemptOrgGrp_]: List of related tax exempt orgs
        """
        return self.IdRelatedTaxExemptOrgGrp


class RecipientBusinessName_(BusinessName_):
    pass


class GrantAmounts_(XmlGroup_):
    """What every table of grants on Schedules I and F reports."""

    CashGrantAmt: CashAmount = 0.0
    NonCashAssistanceAmt: Amount = None
    ValuationMethodUsedDesc: Optional[str] = None


class RecipientTable_(GrantAmounts_):
    RecipientBusinessName: Optional[RecipientBusinessName_] = None
    USAddress: Optional[Address_] = None
    ForeignAddress: Optional[ForeignAddress_] = None
    RecipientEIN: Optional[str] = None
    IRCSectionDesc: Optional[str] = None
    NonCashAssistanceDesc: Optional[str] = None
    PurposeOfGrantTxt: Optional[str] = None

    def get_recipient_name(self) -> Optional[str]:
        """The recipient's name, its lines joined with a space; None when blank."""
        return (
            self.RecipientBusinessName.get_name()
            if self.RecipientBusinessName
            else None
        )


class GrantOrContribution_(RecipientTable_):
    """
    A Form 990-PF grant row, readable like a Schedule I one.

    The form has one amount column, which becomes CashGrantAmt; it does not
    say whether the grant was cash or property. It has no recipient EIN.
    """

    RecipientPersonNm: Optional[str] = None
    RecipientUSAddress: Optional[Address_] = None
    RecipientForeignAddress: Optional[ForeignAddress_] = None
    RecipientRelationshipTxt: Optional[str] = None
    RecipientFoundationStatusTxt: Optional[str] = None
    GrantOrContributionPurposeTxt: Optional[str] = None
    Amt: Amount = None

    @model_validator(mode="after")
    def _fill_schedule_i_names(self):
        if "CashGrantAmt" not in self.model_fields_set:
            self.CashGrantAmt = self.Amt or 0.0
        if self.PurposeOfGrantTxt is None:
            self.PurposeOfGrantTxt = self.GrantOrContributionPurposeTxt
        if self.USAddress is None:
            self.USAddress = self.RecipientUSAddress
        if self.ForeignAddress is None:
            self.ForeignAddress = self.RecipientForeignAddress
        return self

    def get_recipient_name(self) -> Optional[str]:
        """The recipient organization's name, or the person's; None when blank."""
        return super().get_recipient_name() or self.RecipientPersonNm


class GrantsOtherAsstToIndivInUSGrp_(GrantAmounts_):
    """One type of grant to individuals. The form does not name the recipients."""

    GrantTypeTxt: Optional[str] = None
    RecipientCnt: Optional[str] = None
    NonCashAssistanceDesc: Optional[str] = None


class GrantsToOrgOutsideUSGrp_(GrantAmounts_):
    """One grant to a foreign organization. The public file has no recipient name."""

    RegionTxt: Optional[str] = None
    PurposeOfGrantTxt: Optional[str] = None
    MannerOfCashDisbursementTxt: Optional[str] = None
    DescriptionOfNonCashAsstTxt: Optional[str] = None


class ForeignIndividualsGrantsGrp_(GrantAmounts_):
    """One type of grant to foreign individuals, in one region."""

    TypeOfAssistanceTxt: Optional[str] = None
    RegionTxt: Optional[str] = None
    RecipientCnt: Optional[str] = None
    MannerOfCashDisbursementTxt: Optional[str] = None
    DescriptionOfNonCashAsstTxt: Optional[str] = None


class SupplementalInformationDetail_(XmlGroup_):
    FormAndLineReferenceDesc: Optional[str] = None
    ExplanationTxt: Optional[str] = None


class IRS990ScheduleI_(XmlGroup_):
    documentId: Optional[str] = Field(None, alias="@documentId")
    GrantRecordsMaintainedInd: Optional[str] = None
    # Empty when the filer only made grants to individuals (Part III)
    RecipientTable: OneOrMany[RecipientTable_] = []
    GrantsOtherAsstToIndivInUSGrp: OneOrMany[GrantsOtherAsstToIndivInUSGrp_] = []
    Total501c3OrgCnt: Optional[str] = None
    TotalOtherOrgCnt: Optional[str] = None
    SupplementalInformationDetail: OneOrMany[SupplementalInformationDetail_] = []

    def get_grant_recipients(self):
        """
        Get the grants listed in Schedule I Part II: those over $5,000 to
        domestic organizations and governments.

        Returns:
            List[RecipientTable_]: List of grant recipients
        """
        return self.RecipientTable


class IRS990ScheduleF_(XmlGroup_):
    documentId: Optional[str] = Field(None, alias="@documentId")
    GrantsToOrgOutsideUSGrp: OneOrMany[GrantsToOrgOutsideUSGrp_] = []
    ForeignIndividualsGrantsGrp: OneOrMany[ForeignIndividualsGrantsGrp_] = []


class AnalysisOfRevenueAndExpenses_(XmlGroup_):
    ContriRcvdRevAndExpnssAmt: Amount = None
    TotalRevAndExpnssAmt: Amount = None
    ContriPaidRevAndExpnssAmt: Amount = None
    TotalExpensesRevAndExpnssAmt: Amount = None


class Form990PFBalanceSheetsGrp_(XmlGroup_):
    TotalAssetsEOYAmt: Amount = None
    TotalLiabilitiesEOYAmt: Amount = None
    TotNetAstOrFundBalancesEOYAmt: Amount = None


class OfficerDirTrstKeyEmplInfoGrp_(XmlGroup_):
    OfficerDirTrstKeyEmplGrp: OneOrMany[OfficerDirectorTrusteeEmplGrp_] = []
    CompensationHighestPaidEmplGrp: OneOrMany[CompensationHighestPaidEmplGrp_] = []
    CompensationOfHghstPdCntrctGrp: OneOrMany[CompensationOfHghstPdCntrctGrp_] = []


class SupplementaryInformationGrp_(XmlGroup_):
    GrantOrContributionPdDurYrGrp: OneOrMany[GrantOrContribution_] = []
    TotalGrantOrContriPdDurYrAmt: Amount = None
    GrantOrContriApprvForFutGrp: OneOrMany[GrantOrContribution_] = []
    TotalGrantOrContriApprvFutAmt: Amount = None


class TrnsfrTransRlnNonchrtblEOGrp_(XmlGroup_):
    TransferScheduleDetail: OneOrMany[TransferScheduleDetail_] = []
    RelationshipScheduleDetail: OneOrMany[RelationshipScheduleDetail_] = []


class IRS990PF_(XmlGroup_):
    documentId: Optional[str] = Field(None, alias="@documentId")
    FMVAssetsEOYAmt: Amount = None
    AnalysisOfRevenueAndExpenses: Optional[AnalysisOfRevenueAndExpenses_] = None
    Form990PFBalanceSheetsGrp: Optional[Form990PFBalanceSheetsGrp_] = None
    OfficerDirTrstKeyEmplInfoGrp: Optional[OfficerDirTrstKeyEmplInfoGrp_] = None
    SupplementaryInformationGrp: Optional[SupplementaryInformationGrp_] = None
    TrnsfrTransRlnNonchrtblEOGrp: Optional[TrnsfrTransRlnNonchrtblEOGrp_] = None


class ReturnData_(XmlGroup_):
    documentCnt: Optional[str] = Field(None, alias="@documentCnt")
    IRS990: Optional[IRS990_] = None
    IRS990EZ: Optional[IRS990EZ_] = None
    IRS990PF: Optional[IRS990PF_] = None
    IRS990ScheduleA: Optional[IRS990ScheduleA_] = None
    IRS990ScheduleD: Optional[IRS990ScheduleD_] = None
    IRS990ScheduleF: Optional[IRS990ScheduleF_] = None
    IRS990ScheduleI: Optional[IRS990ScheduleI_] = None
    IRS990ScheduleJ: Optional[IRS990ScheduleJ_] = None
    IRS990ScheduleR: Optional[IRS990ScheduleR_] = None
    IRS990T: Optional[IRS990T_] = None
    IRS990TScheduleA: OneOrMany[IRS990TScheduleA_] = []


class Return_(XmlGroup_):
    xmlns: Optional[str] = Field(None, alias="@xmlns")
    xmlns_xsi: Optional[str] = Field(None, alias="@xmlns:xsi")
    xsi_schemaLocation: Optional[str] = Field(None, alias="@xsi:schemaLocation")
    returnVersion: Optional[str] = Field(None, alias="@returnVersion")
    ReturnHeader: ReturnHeader_
    ReturnData: ReturnData_

    @model_validator(mode="after")
    def _has_the_form_it_says(self):
        # Without this, a truncated return would read as one that reports nothing
        form_type = self.ReturnHeader.ReturnTypeCd
        element = MAIN_FORMS.get(form_type)
        if element is None:
            raise ValueError(
                f"unsupported return type {form_type!r}; expected one of {', '.join(MAIN_FORMS)}"
            )
        if getattr(self.ReturnData, element) is None:
            raise ValueError(
                f"the header says Form {form_type} but there is no {element}"
            )
        return self


class FullFiling(XmlGroup_):
    """
    One e-filed Form 990, 990-EZ, 990-PF or 990-T.

    The getters read whichever form was filed. The rows of a 990-EZ or 990-PF
    carry the Form 990 names as well as their own. Where a form has no such
    part, a getter returns an empty list or None and its description says so;
    check `form_type()` to tell that from a part left blank.
    """

    Return: Return_

    @model_validator(mode="before")
    @classmethod
    def _drop_namespace_prefix(cls, data):
        return without_namespace_prefix(data) if isinstance(data, dict) else data

    def form_type(self) -> str:
        """The form filed: "990", "990EZ", "990PF" or "990T"."""
        return self.Return.ReturnHeader.ReturnTypeCd

    def get_ein(self) -> str:
        """The filer's EIN, nine digits."""
        return self.Return.ReturnHeader.Filer.EIN

    def get_tax_year(self) -> int:
        """The tax year in the header: the calendar year the tax period began in."""
        return int(self.Return.ReturnHeader.TaxYr)

    def get_tax_period_end(self) -> str:
        """The last day of the tax period, as YYYY-MM-DD."""
        return self.Return.ReturnHeader.TaxPeriodEndDt

    def _part(self, *path: str):
        """The element at a path below ReturnData, or None if any step is absent."""
        found = self.Return.ReturnData
        for name in path:
            found = getattr(found, name)
            if found is None:
                return None
        return found

    def _rows(self, *paths: tuple[str, ...]) -> list:
        return [row for path in paths for row in self._part(*path) or []]

    def get_compensations(self):
        """
        Get the people and organizations listed with their compensation.

        - Form 990: Part VII Section A (officers, directors, trustees, key
          and highest compensated employees).
        - Form 990-EZ: Part IV, then the five highest-paid employees (Part VI).
        - Form 990-PF: the list of officers, directors, trustees and
          foundation managers, then the five highest-paid employees.
        - Form 990-T: has no such list; always empty.

        Rows from the 990-EZ and 990-PF carry the Form 990 names too, with
        the employees marked HighestCompensatedEmployeeInd. A trustee that is
        an organization has BusinessName and no PersonNm; `get_name()` on the
        row gives whichever was filed.

        Returns:
            List[Form990PartVIISectionAGrp_]: List of compensation
        """
        return self._rows(
            ("IRS990", "Form990PartVIISectionAGrp"),
            ("IRS990EZ", "OfficerDirectorTrusteeEmplGrp"),
            ("IRS990EZ", "CompensationHighestPaidEmplGrp"),
            ("IRS990PF", "OfficerDirTrstKeyEmplInfoGrp", "OfficerDirTrstKeyEmplGrp"),
            (
                "IRS990PF",
                "OfficerDirTrstKeyEmplInfoGrp",
                "CompensationHighestPaidEmplGrp",
            ),
        )

    def get_contractor_compensation(self):
        """
        Get the highest-paid independent contractors: at most five, each paid
        over $100,000 (Form 990 Part VII Section B, Form 990-EZ Part VI) or
        over $50,000 (Form 990-PF). A Form 990-T has no such list.

        Some filers who have none enter one row named "NONE".

        Returns:
            List[ContractorCompensationGrp_]: List of compensation
        """
        return self._rows(
            ("IRS990", "ContractorCompensationGrp"),
            ("IRS990EZ", "CompensationOfHghstPdCntrctGrp"),
            (
                "IRS990PF",
                "OfficerDirTrstKeyEmplInfoGrp",
                "CompensationOfHghstPdCntrctGrp",
            ),
        )

    def get_total_revexp(self):
        """
        Get the year's total revenue and total expenses.

        From Part I of the Form 990, 990-EZ or 990-PF (there, column (a), per
        books). Each is None when the filer left the line blank, which happens
        on the 990-EZ. A Form 990-T reports only unrelated business income, so
        both are None.

        Returns:
            Tuple[float, float]: Total revenue and expenses
        """
        data = self.Return.ReturnData
        if data.IRS990:
            return data.IRS990.CYTotalRevenueAmt, data.IRS990.CYTotalExpensesAmt
        if data.IRS990EZ:
            return data.IRS990EZ.TotalRevenueAmt, data.IRS990EZ.TotalExpensesAmt
        return (
            self._part(
                "IRS990PF", "AnalysisOfRevenueAndExpenses", "TotalRevAndExpnssAmt"
            ),
            self._part(
                "IRS990PF",
                "AnalysisOfRevenueAndExpenses",
                "TotalExpensesRevAndExpnssAmt",
            ),
        )

    def get_grants_paid(self):
        """
        Get the total the filer reports paying in grants during the year.

        - Form 990: Part I line 13, grants and similar amounts paid.
        - Form 990-EZ: line 10.
        - Form 990-PF: Part I line 25 column (a), contributions, gifts and
          grants paid, per books.
        - Form 990-T: not reported; None.

        `get_grant_recipients` usually adds up to less. A Form 990 itemizes
        there only its grants over $5,000 to domestic organizations, and a
        Form 990-EZ itemizes none.

        Returns:
            float: Grants paid, or None if the line is blank
        """
        data = self.Return.ReturnData
        if data.IRS990:
            return data.IRS990.CYGrantsAndSimilarPaidAmt
        if data.IRS990EZ:
            return data.IRS990EZ.GrantsAndSimilarAmountsPaidAmt
        return self._part(
            "IRS990PF", "AnalysisOfRevenueAndExpenses", "ContriPaidRevAndExpnssAmt"
        )

    def get_net_assets(self):
        """
        Get the net assets or fund balances at the end of the year.

        From Part I of the Form 990 or 990-EZ (on the 990-EZ, line 21, or the
        balance sheet's line 27 if that is blank) and the Form 990-PF balance
        sheet, at book value. A Form 990-T does not report them: None.

        Returns:
            float: Net assets
        """
        data = self.Return.ReturnData
        if data.IRS990:
            return data.IRS990.NetAssetsOrFundBalancesEOYAmt
        if data.IRS990EZ:
            if data.IRS990EZ.NetAssetsOrFundBalancesEOYAmt is not None:
                return data.IRS990EZ.NetAssetsOrFundBalancesEOYAmt
            return self._part("IRS990EZ", "NetAssetsOrFundBalancesGrp", "EOYAmt")
        return self._part(
            "IRS990PF", "Form990PFBalanceSheetsGrp", "TotNetAstOrFundBalancesEOYAmt"
        )

    def get_rent_income(self):
        """
        Get the rental properties listed on Form 990-T Schedule A, one row per
        property, over every Schedule A in the return.

        The other forms do not list rents by property: always empty.

        Returns:
            List[RentIncomePropertyGrp_]: List of rent income
        """
        return [
            rent
            for schedule in self.Return.ReturnData.IRS990TScheduleA
            for rent in schedule.RentIncomePropertyGrp
        ]

    def get_disregarded_entities(self):
        """
        Get the disregarded entities listed on Schedule R Part I.

        Only Form 990 filers attach Schedule R; empty for the other forms.

        Returns:
            List[DisregardedEntitiesGrp_]: List of disregarded entities
        """
        return self._rows(("IRS990ScheduleR", "IdDisregardedEntitiesGrp"))

    def get_related_tax_exempt_orgs(self):
        """
        Get the related tax exempt orgs, from Schedule R Part II (Form 990) or
        the Form 990-PF table of relationships with noncharitable exempt
        organizations, which has no EINs. Empty for a Form 990-EZ or 990-T,
        which have no such table.

        Returns:
            List[IdRelatedTaxExemptOrgGrp_]: List of related tax exempt orgs
        """
        return self._rows(
            ("IRS990ScheduleR", "IdRelatedTaxExemptOrgGrp"),
            ("IRS990PF", "TrnsfrTransRlnNonchrtblEOGrp", "RelationshipScheduleDetail"),
        )

    def get_transactions_related_orgs(self):
        """
        Get the transactions with related orgs, from Schedule R Part V (Form
        990) or the Form 990-PF table of transfers to and transactions with
        noncharitable exempt organizations. Empty for a Form 990-EZ or 990-T,
        which have no such table.

        Returns:
            List[TransactionsRelatedOrgGrp_]: List of transactions with related orgs
        """
        return self._rows(
            ("IRS990ScheduleR", "TransactionsRelatedOrgGrp"),
            ("IRS990PF", "TrnsfrTransRlnNonchrtblEOGrp", "TransferScheduleDetail"),
        )

    def get_grant_recipients(self):
        """
        Get the grants the return lists one by one, with their recipients.

        - Form 990: Schedule I Part II, which lists only grants to domestic
          organizations and governments that received over $5,000. The total
          the filer reports, IRS990.CYGrantsAndSimilarPaidAmt, also covers
          smaller grants, grants to individuals (`get_grants_to_individuals`)
          and foreign grants (`get_foreign_grants`,
          `get_foreign_grants_to_individuals`).
        - Form 990-PF: grants and contributions paid during the year, to
          organizations and individuals, domestic or foreign, with no EINs.
          Grants approved but not yet paid are in
          `get_grants_approved_for_future_payment`.
        - Form 990-EZ: has no list of grants; always empty. The total is in
          IRS990EZ.GrantsAndSimilarAmountsPaidAmt.
        - Form 990-T: does not report grants; always empty.

        Returns:
            List[RecipientTable_]: List of grant recipients
        """
        return self._rows(
            ("IRS990ScheduleI", "RecipientTable"),
            (
                "IRS990PF",
                "SupplementaryInformationGrp",
                "GrantOrContributionPdDurYrGrp",
            ),
        )

    def get_grants_approved_for_future_payment(self):
        """
        Get the grants a Form 990-PF filer approved for payment in later years.
        Empty for the other forms, which do not report them.

        Returns:
            List[GrantOrContribution_]: Rows like those of `get_grant_recipients`
        """
        return self._rows(
            ("IRS990PF", "SupplementaryInformationGrp", "GrantOrContriApprvForFutGrp")
        )

    def get_grants_to_individuals(self):
        """
        Get the grants to domestic individuals from Schedule I Part III (Form
        990), one row per type of grant, with a count of recipients and no
        names. A Form 990-PF lists its grants to individuals among
        `get_grant_recipients`; the other forms do not list any.

        Returns:
            List[GrantsOtherAsstToIndivInUSGrp_]: List of types of grant
        """
        return self._rows(("IRS990ScheduleI", "GrantsOtherAsstToIndivInUSGrp"))

    def get_foreign_grants(self):
        """
        Get the grants to foreign organizations from Schedule F Part II (Form
        990). The public file does not carry the recipients' names. A Form
        990-PF lists its foreign grants among `get_grant_recipients`; the
        other forms do not list any.

        Returns:
            List[GrantsToOrgOutsideUSGrp_]: List of grants
        """
        return self._rows(("IRS990ScheduleF", "GrantsToOrgOutsideUSGrp"))

    def get_foreign_grants_to_individuals(self):
        """
        Get the grants to foreign individuals from Schedule F Part III (Form
        990), one row per type of grant and region, with a count of recipients
        and no names. Empty for the other forms.

        Returns:
            List[ForeignIndividualsGrantsGrp_]: List of types of grant
        """
        return self._rows(("IRS990ScheduleF", "ForeignIndividualsGrantsGrp"))

    def get_supplemental_information(self):
        """
        Get the explanations in Schedule I Part IV (Form 990), about grants.

        Other schedules have their own, reachable under ReturnData; the
        general one for a Form 990 or 990-EZ is IRS990ScheduleO. Empty for a
        return without Schedule I.

        Returns:
            List[SupplementalInformationDetail_]: List of explanations
        """
        return self._rows(("IRS990ScheduleI", "SupplementalInformationDetail"))

    def get_description(self):
        """
        Get the organization's own description of its mission or activities
        (Form 990 Part I line 1) or primary exempt purpose (Form 990-EZ Part
        III). Forms 990-PF and 990-T do not ask for one: None.

        Returns:
            str: Description of the organization
        """
        data = self.Return.ReturnData
        if data.IRS990:
            return data.IRS990.ActivityOrMissionDesc
        return data.IRS990EZ.PrimaryExemptPurposeTxt if data.IRS990EZ else None

    def get_name(self):
        """
        Get the filer's name from the return header, its lines joined with
        one space.

        Returns:
            str: Name of the organization
        """
        return self.Return.ReturnHeader.Filer.BusinessName.get_name()
