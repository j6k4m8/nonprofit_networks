"""
FullFiling against real return structure.

The returns under fixtures/returns are invented, but built from the shapes
real returns have. `read_xml` is a second reader, on ElementTree and sharing
no code with the library, that says what each getter should return; the same
comparison runs over real returns when NONPROFIT_NETWORKS_RETURNS_DIRS is set.
"""

import copy
import math
import os
import re
import xml.etree.ElementTree as ET
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import pytest
import xmltodict
from pydantic import BaseModel, ValidationError

from nonprofit_networks import response_types
from nonprofit_networks.response_types import (
    Form990PartVIISectionAGrp_,
    FullFiling,
    RecipientTable_,
)

FIXTURES = sorted((Path(__file__).parent / "fixtures" / "returns").glob("*.xml"))


def load(name: str) -> FullFiling:
    return FullFiling(**load_dict(name))


def load_dict(name: str) -> dict:
    path = Path(__file__).parent / "fixtures" / "returns" / f"{name}.xml"
    return xmltodict.parse(path.read_bytes())


# --- The second reader ---------------------------------------------------------


def text(element, path):
    found = None if element is None else element.find(path)
    value = (found.text or "").strip() if found is not None else ""
    return value or None


def number(element, *paths):
    for path in paths:
        value = text(element, path)
        if value is not None:
            return float(value)
    return None


def total(element, *paths):
    values = [n for n in (number(element, path) for path in paths) if n is not None]
    return sum(values) if values else None


def name_of(element, *paths):
    """Business name lines joined with a space, or a person's name."""
    for path in paths:
        found = None if element is None else element.find(path)
        if found is None:
            continue
        lines = [
            text(found, "BusinessNameLine1Txt"),
            text(found, "BusinessNameLine2Txt"),
        ]
        name = " ".join(line for line in lines if line) or (found.text or "").strip()
        if name:
            return name
    return None


def filled(root, path):
    """The elements at a path, without those that are entirely blank."""
    return [e for e in root.findall(path) if len(e)]


def read_xml(content: bytes) -> dict:
    root = ET.fromstring(content)
    for element in root.iter():
        element.tag = element.tag.rsplit("}", 1)[-1]
    header, data = root.find("ReturnHeader"), root.find("ReturnData")
    f990, ez, pf = (data.find(tag) for tag in ("IRS990", "IRS990EZ", "IRS990PF"))
    pf_people = "IRS990PF/OfficerDirTrstKeyEmplInfoGrp/"
    pf_grants = "IRS990PF/SupplementaryInformationGrp/"
    pf_exempt = "IRS990PF/TrnsfrTransRlnNonchrtblEOGrp/"

    def pf_grant(g):
        return (
            name_of(g, "RecipientBusinessName", "RecipientPersonNm"),
            None,
            number(g, "Amt") or 0.0,
            None,
            text(g, "GrantOrContributionPurposeTxt"),
        )

    facts = {
        "form_type": text(header, "ReturnTypeCd"),
        "ein": text(header, "Filer/EIN"),
        "tax_year": int(text(header, "TaxYr")),
        "tax_period_end": text(header, "TaxPeriodEndDt"),
        "name": name_of(header, "Filer/BusinessName"),
        "grants": [
            (
                name_of(g, "RecipientBusinessName"),
                text(g, "RecipientEIN"),
                number(g, "CashGrantAmt") or 0.0,
                number(g, "NonCashAssistanceAmt"),
                text(g, "PurposeOfGrantTxt"),
            )
            for g in filled(data, "IRS990ScheduleI/RecipientTable")
        ]
        + [
            pf_grant(g)
            for g in filled(data, pf_grants + "GrantOrContributionPdDurYrGrp")
        ],
        "future_grants": [
            pf_grant(g) for g in filled(data, pf_grants + "GrantOrContriApprvForFutGrp")
        ],
        "grants_to_individuals": [
            (
                text(g, "GrantTypeTxt"),
                number(g, "CashGrantAmt") or 0.0,
                number(g, "NonCashAssistanceAmt"),
            )
            for g in filled(data, "IRS990ScheduleI/GrantsOtherAsstToIndivInUSGrp")
        ],
        "foreign_grants": [
            (text(g, "RegionTxt"), number(g, "CashGrantAmt") or 0.0)
            for g in filled(data, "IRS990ScheduleF/GrantsToOrgOutsideUSGrp")
        ],
        "foreign_grants_to_individuals": [
            (text(g, "TypeOfAssistanceTxt"), number(g, "CashGrantAmt") or 0.0)
            for g in filled(data, "IRS990ScheduleF/ForeignIndividualsGrantsGrp")
        ],
        "compensations": [
            (
                name_of(p, "PersonNm", "BusinessName"),
                text(p, "TitleTxt"),
                number(p, "AverageHoursPerWeekRt"),
                number(p, "ReportableCompFromOrgAmt"),
                number(p, "ReportableCompFromRltdOrgAmt"),
                number(p, "OtherCompensationAmt"),
            )
            for p in filled(data, "IRS990/Form990PartVIISectionAGrp")
        ]
        + [
            (
                name_of(p, "PersonNm", "BusinessName"),
                text(p, "TitleTxt"),
                number(p, "AverageHrsPerWkDevotedToPosRt", "AverageHoursPerWeekRt"),
                number(p, "CompensationAmt"),
                None,
                total(
                    p,
                    "EmployeeBenefitProgramAmt",
                    "EmployeeBenefitsAmt",
                    "ExpenseAccountOtherAllwncAmt",
                    "ExpenseAccountAmt",
                ),
            )
            for path in (
                "IRS990EZ/OfficerDirectorTrusteeEmplGrp",
                "IRS990EZ/CompensationHighestPaidEmplGrp",
                pf_people + "OfficerDirTrstKeyEmplGrp",
                pf_people + "CompensationHighestPaidEmplGrp",
            )
            for p in filled(data, path)
        ],
        "contractors": [
            (
                name_of(c, "ContractorName/BusinessName", "ContractorName/PersonNm"),
                text(c, "ServicesDesc"),
                number(c, "CompensationAmt"),
            )
            for c in filled(data, "IRS990/ContractorCompensationGrp")
        ]
        + [
            (
                name_of(c, "BusinessName", "PersonNm"),
                text(c, "ServiceTypeTxt"),
                number(c, "CompensationAmt"),
            )
            for path in (
                "IRS990EZ/CompensationOfHghstPdCntrctGrp",
                pf_people + "CompensationOfHghstPdCntrctGrp",
            )
            for c in filled(data, path)
        ],
        "disregarded_entities": [
            (name_of(o, "DisregardedEntityName"), text(o, "EIN"))
            for o in filled(data, "IRS990ScheduleR/IdDisregardedEntitiesGrp")
        ],
        "related_orgs": [
            (
                name_of(o, "DisregardedEntityName", "OrganizationBusinessName"),
                text(o, "EIN"),
            )
            for path in (
                "IRS990ScheduleR/IdRelatedTaxExemptOrgGrp",
                pf_exempt + "RelationshipScheduleDetail",
            )
            for o in filled(data, path)
        ],
        "transactions": [
            (
                name_of(t, "OtherOrganizationName", "NoncharitableExemptOrgName"),
                number(t, "InvolvedAmt"),
            )
            for path in (
                "IRS990ScheduleR/TransactionsRelatedOrgGrp",
                pf_exempt + "TransferScheduleDetail",
            )
            for t in filled(data, path)
        ],
        "rents": [
            number(r, "TotalRentsByPropertyAmt")
            for r in filled(data, "IRS990TScheduleA/RentIncomePropertyGrp")
        ],
        "supplemental": [
            text(s, "ExplanationTxt")
            for s in filled(data, "IRS990ScheduleI/SupplementalInformationDetail")
        ],
        "revexp": (None, None),
        "net_assets": None,
        "grants_paid": None,
        "description": None,
    }
    if f990 is not None:
        facts["revexp"] = (
            number(f990, "CYTotalRevenueAmt"),
            number(f990, "CYTotalExpensesAmt"),
        )
        facts["net_assets"] = number(f990, "NetAssetsOrFundBalancesEOYAmt")
        facts["grants_paid"] = number(f990, "CYGrantsAndSimilarPaidAmt")
        facts["description"] = text(f990, "ActivityOrMissionDesc")
    elif ez is not None:
        facts["revexp"] = number(ez, "TotalRevenueAmt"), number(ez, "TotalExpensesAmt")
        facts["net_assets"] = number(
            ez, "NetAssetsOrFundBalancesEOYAmt", "NetAssetsOrFundBalancesGrp/EOYAmt"
        )
        facts["grants_paid"] = number(ez, "GrantsAndSimilarAmountsPaidAmt")
        facts["description"] = text(ez, "PrimaryExemptPurposeTxt")
    elif pf is not None:
        books = pf.find("AnalysisOfRevenueAndExpenses")
        facts["revexp"] = (
            number(books, "TotalRevAndExpnssAmt"),
            number(books, "TotalExpensesRevAndExpnssAmt"),
        )
        facts["net_assets"] = number(
            pf, "Form990PFBalanceSheetsGrp/TotNetAstOrFundBalancesEOYAmt"
        )
        facts["grants_paid"] = number(books, "ContriPaidRevAndExpnssAmt")
    return facts


def read_filing(filing: FullFiling) -> dict:
    """The same facts, from the library's getters."""

    def grant(g):
        return (
            g.get_recipient_name(),
            g.RecipientEIN,
            g.CashGrantAmt,
            g.NonCashAssistanceAmt,
            g.PurposeOfGrantTxt,
        )

    return {
        "form_type": filing.form_type(),
        "ein": filing.get_ein(),
        "tax_year": filing.get_tax_year(),
        "tax_period_end": filing.get_tax_period_end(),
        "name": filing.get_name(),
        "grants": [grant(g) for g in filing.get_grant_recipients()],
        "future_grants": [
            grant(g) for g in filing.get_grants_approved_for_future_payment()
        ],
        "grants_to_individuals": [
            (g.GrantTypeTxt, g.CashGrantAmt, g.NonCashAssistanceAmt)
            for g in filing.get_grants_to_individuals()
        ],
        "foreign_grants": [
            (g.RegionTxt, g.CashGrantAmt) for g in filing.get_foreign_grants()
        ],
        "foreign_grants_to_individuals": [
            (g.TypeOfAssistanceTxt, g.CashGrantAmt)
            for g in filing.get_foreign_grants_to_individuals()
        ],
        "compensations": [
            (
                p.get_name(),
                p.TitleTxt,
                p.AverageHoursPerWeekRt,
                p.ReportableCompFromOrgAmt,
                p.ReportableCompFromRltdOrgAmt,
                p.OtherCompensationAmt,
            )
            for p in filing.get_compensations()
        ],
        "contractors": [
            (c.get_contractor_name(), c.ServicesDesc, c.CompensationAmt)
            for c in filing.get_contractor_compensation()
        ],
        "disregarded_entities": [
            (o.DisregardedEntityName and o.DisregardedEntityName.get_name(), o.EIN)
            for o in filing.get_disregarded_entities()
        ],
        "related_orgs": [
            (o.DisregardedEntityName and o.DisregardedEntityName.get_name(), o.EIN)
            for o in filing.get_related_tax_exempt_orgs()
        ],
        "transactions": [
            (
                t.OtherOrganizationName and t.OtherOrganizationName.get_name(),
                t.InvolvedAmt,
            )
            for t in filing.get_transactions_related_orgs()
        ],
        "rents": [r.TotalRentsByPropertyAmt for r in filing.get_rent_income()],
        "supplemental": [
            s.ExplanationTxt for s in filing.get_supplemental_information()
        ],
        "revexp": filing.get_total_revexp(),
        "net_assets": filing.get_net_assets(),
        "grants_paid": filing.get_grants_paid(),
        "description": filing.get_description(),
    }


def is_amount(name: str) -> bool:
    return name.lstrip("@").rsplit("@", 1)[-1].endswith(("Amt", "Amount"))


def model_values(value, name="Return"):
    """(element or attribute name, value) for everything a model holds."""
    if isinstance(value, BaseModel):
        fields = type(value).model_fields
        for key, v in value:
            field = fields.get(key)
            yield from model_values(v, (field.alias if field else None) or key)
    elif isinstance(value, dict):
        for key, v in value.items():
            yield from model_values(v, name if key == "#text" else key)
    elif isinstance(value, list):
        for v in value:
            yield from model_values(v, name)
    else:
        yield name, value


def lost_or_untyped(content: bytes, filing: FullFiling) -> list:
    """Text and attributes of the XML the model does not hold; amounts not floats."""
    held, wrong = Counter(), []
    for name, value in model_values(filing.Return.ReturnData):
        if is_amount(name) and not (value is None or type(value) is float):
            wrong.append((name, value))
        # An attribute of a value is held as Element@attribute
        held[name.rsplit("@", 1)[-1], value] += 1
    filed = Counter()
    data = next(e for e in ET.fromstring(content) if e.tag.endswith("}ReturnData"))
    for element in data.iter():
        pairs = [(element.tag.rsplit("}", 1)[-1], (element.text or "").strip())]
        pairs += element.attrib.items()
        for name, value in pairs:
            if value and not (is_amount(name) and value == "RESTRICTED"):
                numeric = is_amount(name) or name.endswith("Rt")
                filed[name, float(value) if numeric else value] += 1
    lost = [
        (name, value, n)
        for (name, value), n in filed.items()
        # A few rates are not declared, so they stay text
        if held[name, value] < n and held[name, value] + _as_text(held, name, value) < n
    ]
    return wrong + lost


def _as_text(held, name, value):
    if not name.endswith("Rt"):
        return 0
    return sum(
        n
        for (key, v), n in held.items()
        if key == name and isinstance(v, str) and float(v) == value
    )


# --- The invented returns ------------------------------------------------------


@pytest.mark.parametrize("path", FIXTURES, ids=lambda p: p.stem)
def test_getters_match_a_second_reader(path):
    content = path.read_bytes()
    filing = FullFiling(**xmltodict.parse(content))
    assert read_filing(filing) == read_xml(content)
    assert lost_or_untyped(content, filing) == []


def test_grantmaker_990():
    filing = load("990_grantmaker")
    assert filing.form_type() == "990"
    assert filing.get_ein() == "000000001"
    assert filing.get_tax_year() == 2023
    assert filing.get_tax_period_end() == "2024-06-30"
    assert filing.get_name() == "EXAMPLE GIVING FUND FOR COMMUNITY TESTING INC"
    assert filing.get_description() == "TO FUND INVENTED PROJECTS"
    assert filing.get_total_revexp() == (9_000_000.0, 8_000_000.0)
    assert filing.get_net_assets() == 12_345_678.0
    assert filing.get_grants_paid() == 7_075_000.0

    food, land, village = filing.get_grant_recipients()
    assert food.get_recipient_name() == "SAMPLE COUNTY FOOD PANTRY OF THE PLAINS"
    assert (food.RecipientEIN, food.CashGrantAmt) == ("000000011", 5_000_000.0)
    # Entirely non-cash: no CashGrantAmt on the form
    assert (land.CashGrantAmt, land.NonCashAssistanceAmt) == (0.0, 2_000_000.0)
    assert land.NonCashAssistanceDesc == "SECURITIES"
    assert land.ValuationMethodUsedDesc == "FMV"
    assert village.USAddress is None
    assert village.ForeignAddress.CountryCd == "CA"
    assert village.RecipientEIN is village.PurposeOfGrantTxt is None
    assert village.NonCashAssistanceAmt is None

    president, trustee, former = filing.get_compensations()
    assert president.PersonNm == president.get_name() == "Marigold Placeholder"
    assert president.ReportableCompFromOrgAmt == 150_000.0
    assert president.ReportableCompFromRltdOrgAmt == 2_000.0
    assert president.OtherCompensationAmt == 18_000.0
    assert president.AverageHoursPerWeekRt == 40.0
    assert trustee.PersonNm is None
    assert trustee.get_name() == "EXAMPLE TRUST COMPANY OF NOWHERE"
    assert trustee.InstitutionalTrusteeInd == "X"
    assert former.FormerOfcrDirectorTrusteeInd == "X"
    assert former.ReportableCompFromOrgAmt is None

    [foreign] = filing.get_foreign_grants()
    assert (foreign.RegionTxt, foreign.CashGrantAmt) == ("Europe", 61_000.0)
    [awards] = filing.get_foreign_grants_to_individuals()
    assert (awards.RecipientCnt, awards.CashGrantAmt) == ("3", 4_000.0)
    assert filing.get_grants_to_individuals() == []

    [entity] = filing.get_disregarded_entities()
    assert entity.ForeignAddress.CityNm == "London"
    assert entity.TotalIncomeAmt == 1_200.0
    [related] = filing.get_related_tax_exempt_orgs()
    assert related.EIN == "000000013"
    assert filing.Return.ReturnData.IRS990ScheduleR.get_related_tax_exempt_orgs() == [
        related
    ]
    [transaction] = filing.get_transactions_related_orgs()
    assert (transaction.TransactionTypeTxt, transaction.InvolvedAmt) == ("B", 88_000.0)
    [note] = filing.get_supplemental_information()
    assert note.FormAndLineReferenceDesc == "PART I, LINE 2"


def test_sparse_990():
    filing = load("990_sparse")
    assert filing.get_grant_recipients() == []
    cash, laptops = filing.get_grants_to_individuals()
    assert (cash.CashGrantAmt, cash.NonCashAssistanceAmt) == (60_000.0, None)
    assert (laptops.CashGrantAmt, laptops.NonCashAssistanceAmt) == (0.0, 30_000.0)
    assert [p.PersonNm for p in filing.get_compensations()] == ["Juniper Mockford"]
    assert len(filing.get_disregarded_entities()) == 2
    assert filing.get_transactions_related_orgs() == []
    assert filing.get_net_assets() == -5_000.0


def test_990ez():
    filing = load("990ez")
    assert filing.form_type() == "990EZ"
    assert filing.get_name() == "EXAMPLE NEIGHBORS ASSOCIATION"
    assert filing.get_total_revexp() == (165_773.0, 250_015.0)
    assert filing.get_net_assets() == 42_067.0
    assert filing.get_grants_paid() == 9_000.0
    assert filing.get_description() == "HELPING INVENTED NEIGHBORS"
    assert filing.get_grant_recipients() == []
    president, trustee, employee = filing.get_compensations()
    assert isinstance(president, Form990PartVIISectionAGrp_)
    assert president.PersonNm == "Clementine Fauxworth"
    assert president.AverageHoursPerWeekRt == 20.0
    assert president.ReportableCompFromOrgAmt == president.CompensationAmt == 46_796.0
    assert president.ReportableCompFromRltdOrgAmt is None
    assert president.OtherCompensationAmt == 1_500.0
    assert president.HighestCompensatedEmployeeInd is None
    assert trustee.get_name() == "EXAMPLE STEWARDSHIP CO"
    assert trustee.OtherCompensationAmt is None
    assert employee.HighestCompensatedEmployeeInd == "X"
    assert employee.OtherCompensationAmt == 9_000.0
    [contractor] = filing.get_contractor_compensation()
    assert contractor.ContractorName == {
        "BusinessName": {
            "BusinessNameLine1Txt": "EXAMPLE BUILDERS",
            "BusinessNameLine2Txt": "AND SONS",
        }
    }
    assert contractor.get_contractor_name() == "EXAMPLE BUILDERS AND SONS"
    assert contractor.ContractorAddress["USAddress"]["CityNm"] == "Dayton"
    assert (contractor.ServicesDesc, contractor.CompensationAmt) == (
        "ROOFING",
        120_000.0,
    )


def test_990ez_lines_left_blank_are_none_not_zero():
    filing = load("990ez_blank_lines")
    assert filing.get_total_revexp() == (None, None)
    # Line 21 is blank; line 27 of the balance sheet is the same figure
    assert filing.get_net_assets() == 650.0


def test_990pf():
    filing = load("990pf")
    assert filing.form_type() == "990PF"
    assert filing.get_total_revexp() == (90_000.0, 118_394.0)
    assert filing.get_net_assets() == 1_999_000.0
    assert filing.get_grants_paid() == 48_394.0
    assert filing.get_description() is None

    theatre, person, relief = filing.get_grant_recipients()
    assert isinstance(theatre, RecipientTable_)
    assert theatre.get_recipient_name() == "EXAMPLE CHILDRENS THEATRE"
    assert theatre.CashGrantAmt == theatre.Amt == 37_394.0
    assert theatre.NonCashAssistanceAmt is theatre.RecipientEIN is None
    assert theatre.PurposeOfGrantTxt == "NEW STAGE"
    assert theatre.GrantOrContributionPurposeTxt == "NEW STAGE"
    assert theatre.RecipientFoundationStatusTxt == "PC"
    assert theatre.USAddress.CityNm == theatre.RecipientUSAddress.CityNm == "Austin"
    assert person.get_recipient_name() == "Tansy Notreal"
    assert relief.ForeignAddress.CountryCd == "KE"
    [future] = filing.get_grants_approved_for_future_payment()
    assert future.CashGrantAmt == 20_000.0

    trustee, bank, employee = filing.get_compensations()
    assert (trustee.PersonNm, trustee.ReportableCompFromOrgAmt) == (
        "Hazel Madeup",
        30_000.0,
    )
    assert trustee.OtherCompensationAmt == 750.0
    assert bank.get_name() == "EXAMPLE BANK NA"
    assert employee.HighestCompensatedEmployeeInd == "X"
    [contractor] = filing.get_contractor_compensation()
    assert contractor.ContractorName == {"PersonNm": "Linden Mockup"}
    [org] = filing.get_related_tax_exempt_orgs()
    assert org.DisregardedEntityName.get_name() == "MADEUP CIVIC LEAGUE"
    assert org.ExemptCodeSectionTxt == "501(C)(4)"
    [transfer] = filing.get_transactions_related_orgs()
    assert transfer.OtherOrganizationName.get_name() == "MADEUP CIVIC LEAGUE"
    assert (transfer.TransactionTypeTxt, transfer.InvolvedAmt) == ("CASH GIFT", 2_500.0)


def test_990t_has_no_grants_officers_or_net_assets():
    filing = load("990t_one_schedule")
    assert filing.form_type() == "990T"
    assert filing.get_grant_recipients() == filing.get_compensations() == []
    assert filing.get_net_assets() is None
    assert filing.get_grants_paid() is None
    assert filing.get_total_revexp() == (None, None)
    form = filing.Return.ReturnData.IRS990T
    assert form.NetOperatingLossDeductionAmt == 0.0
    assert form.SpecificDeductionAmt == 1_000.0
    assert form.BookValueAssetsEOYAmt is None
    assert form.BooksInCareOfDetail.BusinessName.get_name() == "EXAMPLE CHAPEL"


def test_990t_rent_income_is_by_property_over_all_schedules():
    [rent] = load("990t_one_schedule").get_rent_income()
    assert rent.TotalRentsByPropertyAmt == 5_000.0
    assert rent.DeductionsConnectedRentIncmAmt == 500.0
    filing = load("990t_two_schedules")
    rents = filing.get_rent_income()
    assert [r.TotalRentsByPropertyAmt for r in rents] == [3_000.0, 2_000.0, 1_000.0]
    form = filing.Return.ReturnData.IRS990T
    assert form.NetOperatingLossDeductionAmt == 120.0
    assert [n.AvlblPost2017NOLCarryoverAmt for n in form.Post2017NOLCarryoverGrp] == [
        300.0,
        400.0,
    ]


# --- Amounts --------------------------------------------------------------------

AMOUNT_PATHS = [
    ("IRS990", "NetAssetsOrFundBalancesEOYAmt"),  # declared
    ("IRS990", "PYTotalRevenueAmt"),  # not declared
    ("IRS990", "TotalRevenueGrp", "TotalRevenueColumnAmt"),  # not declared, nested
    ("IRS990ScheduleI", "RecipientTable", 0, "CashGrantAmt"),
    ("IRS990ScheduleI", "RecipientTable", 0, "NonCashAssistanceAmt"),
]


def with_amount(path, value) -> dict:
    doc = load_dict("990_grantmaker")
    group = doc["Return"]["ReturnData"]
    for key in path[:-1]:
        group = group[key]
    group[path[-1]] = value
    return doc


def get_amount(filing, path):
    found = filing.Return.ReturnData
    for key in path:
        found = (
            found[key]
            if isinstance(found, (dict, list, tuple))
            else getattr(found, key)
        )
    return found


@pytest.mark.parametrize("path", AMOUNT_PATHS, ids=lambda p: p[-1])
@pytest.mark.parametrize(
    "bad",
    ["215,000", "$5", "NaN", "inf", "-Infinity", "1e999", "1_000", "N/A"],
)
def test_an_amount_that_is_not_a_finite_number_is_an_error(path, bad):
    with pytest.raises(ValidationError) as e:
        FullFiling(**with_amount(path, bad))
    assert "not a" in str(e.value) and bad in str(e.value)
    assert path[-1] in str(e.value)


@pytest.mark.parametrize("path", AMOUNT_PATHS, ids=lambda p: p[-1])
@pytest.mark.parametrize("blank", [None, "", "  "])
def test_a_blank_amount_is_none(path, blank):
    filing = FullFiling(**with_amount(path, blank))
    expected = 0.0 if path[-1] == "CashGrantAmt" else None
    assert get_amount(filing, path) == expected


@pytest.mark.parametrize("path", AMOUNT_PATHS, ids=lambda p: p[-1])
def test_an_amount_is_a_float_with_or_without_attributes(path):
    filing = FullFiling(**with_amount(path, "-1234"))
    assert get_amount(filing, path) == -1234.0
    assert type(get_amount(filing, path)) is float
    filing = FullFiling(
        **with_amount(path, {"@referenceDocumentId": "X1", "#text": "1234"})
    )
    assert get_amount(filing, path) == 1234.0


def test_a_withheld_amount_is_an_error_where_none_is_expected():
    """The IRS's redaction mark; read as blank, a grant would count as $0."""
    path = ("IRS990ScheduleI", "RecipientTable", 0, "CashGrantAmt")
    with pytest.raises(ValidationError, match="not an amount: 'RESTRICTED'"):
        FullFiling(**with_amount(path, "RESTRICTED"))


def test_attributes_are_kept_beside_the_value():
    data = load("990ez").Return.ReturnData
    president = data.IRS990EZ.OfficerDirectorTrusteeEmplGrp[0]
    assert getattr(president, "PersonNm@referenceDocumentId") == "IRS990ScheduleO"
    assert data.IRS990EZ.FundraisingGrossIncomeAmt == 5_773.0
    prior = getattr(
        data.IRS990EZ, "FundraisingGrossIncomeAmt@fndrsngEventContriPrevRptAmt"
    )
    assert prior == 1_500.0


# --- What must not be lost, and what must not be accepted --------------------------


def test_undeclared_elements_stay_reachable():
    data = load("990_grantmaker").Return.ReturnData
    [contributors] = [data.IRS990ScheduleB["ContributorInformationGrp"]]
    assert (
        contributors["ContributorBusinessName"]["BusinessNameLine1Txt"] == "RESTRICTED"
    )
    # The IRS prints RESTRICTED for the amount too; an amount is never text
    assert contributors["TotalContributionsAmt"] is None
    assert data.IRS990.PYTotalRevenueAmt == 1_910_664.0
    assert data.IRS990.BusinessRlnWithOfficerEntInd["#text"] == "true"
    assert data.IRS990ScheduleD.LandGrp == {"BookValueAmt": 70_000.0}
    assert data.IRS990.Organization501cInd["@organization501cTypeTxt"] == "4"
    managers = load("990pf").Return.ReturnData.IRS990PF.SupplementaryInformationGrp
    assert managers.ContributingManagerNm == ["Hazel Madeup", "Alder Fictive"]


@pytest.mark.parametrize("path", FIXTURES, ids=lambda p: p.stem)
def test_loading_does_not_change_the_dict_and_round_trips(path):
    doc = xmltodict.parse(path.read_bytes())
    before = copy.deepcopy(doc)
    filing = FullFiling(**doc)
    assert doc == before
    again = FullFiling(**filing.model_dump(by_alias=True))
    assert read_filing(again) == read_filing(filing)


@pytest.mark.parametrize("path", FIXTURES, ids=lambda p: p.stem)
def test_a_return_whose_elements_have_a_namespace_prefix(path):
    """Seen in real returns: <irs:Return xmlns:irs="http://www.irs.gov/efile">."""
    content = path.read_text()
    prefixed = re.sub(r"<(/?)(?=[A-Za-z])", r"<\1irs:", content)
    prefixed = prefixed.replace("xmlns=", "xmlns:irs=").replace(
        " referenceDocumentId=", " irs:referenceDocumentId="
    )
    doc = xmltodict.parse(prefixed)
    assert list(doc) == ["irs:Return"]
    filing = FullFiling(**doc)
    assert read_filing(filing) == read_xml(content.encode())
    assert lost_or_untyped(content.encode(), filing) == []


# Without these the return cannot be identified
IDENTITY = {
    "ReturnTypeCd",
    "TaxYr",
    "TaxPeriodEndDt",
    "EIN",
    "BusinessName",
    "BusinessNameLine1Txt",
    "Filer",
    "ReturnHeader",
    "ReturnData",
    "Return",
}


def all_models(cls=response_types.XmlGroup_):
    return [cls] + [m for sub in cls.__subclasses__() for m in all_models(sub)]


def test_only_what_identifies_a_return_is_required():
    required = {
        (model.__name__, name)
        for model in all_models()
        for name, field in model.model_fields.items()
        if field.is_required()
    }
    assert required == {
        ("FullFiling", "Return"),
        ("Return_", "ReturnHeader"),
        ("Return_", "ReturnData"),
        ("ReturnHeader_", "ReturnTypeCd"),
        ("ReturnHeader_", "TaxYr"),
        ("ReturnHeader_", "TaxPeriodEndDt"),
        ("ReturnHeader_", "Filer"),
        ("Filer_", "EIN"),
        ("Filer_", "BusinessName"),
        ("FilerName_", "BusinessNameLine1Txt"),
    }


def elements(node, path=()):
    """Path of every element in an xmltodict dict."""
    items = node.items() if isinstance(node, dict) else enumerate(node)
    for key, value in items:
        if isinstance(key, str) and key.startswith(("@", "#")):
            continue
        yield path + (key,)
        if isinstance(value, (dict, list)):
            yield from elements(value, path + (key,))


def at(doc, path):
    for key in path:
        doc = doc[key]
    return doc


def identifies_the_return(path):
    main_form = len(path) == 3 and path[-1] in response_types.MAIN_FORMS.values()
    in_filer = len(path) <= 3 or path[:3] == ("Return", "ReturnHeader", "Filer")
    return main_form or (in_filer and path[-1] in IDENTITY)


@pytest.mark.parametrize("path", FIXTURES, ids=lambda p: p.stem)
def test_any_other_element_can_be_absent_blank_or_carry_an_attribute(path):
    doc = xmltodict.parse(path.read_bytes())
    for where in list(elements(doc)):
        value = at(doc, where)
        if not identifies_the_return(where):
            absent, blank = copy.deepcopy(doc), copy.deepcopy(doc)
            del at(absent, where[:-1])[where[-1]]
            at(blank, where[:-1])[where[-1]] = None
            FullFiling(**absent)
            FullFiling(**blank)
        if isinstance(value, str) and not isinstance(where[-1], int):
            attributed = copy.deepcopy(doc)
            at(attributed, where[:-1])[where[-1]] = {"@softwareId": "1", "#text": value}
            assert read_filing(FullFiling(**attributed)) == read_filing(
                FullFiling(**doc)
            )


@pytest.mark.parametrize("path", FIXTURES, ids=lambda p: p.stem)
@pytest.mark.parametrize("missing", ["EIN", "BusinessName", "TaxYr", "TaxPeriodEndDt"])
def test_a_return_that_cannot_be_identified_is_an_error(path, missing):
    doc = xmltodict.parse(path.read_bytes())
    header = doc["Return"]["ReturnHeader"]
    del (header["Filer"] if missing in header["Filer"] else header)[missing]
    with pytest.raises(ValidationError, match=missing):
        FullFiling(**doc)


@pytest.mark.parametrize(
    "field, bad",
    [
        ("EIN", "12345678"),
        ("EIN", "12-3456789"),
        ("EIN", None),
        ("TaxYr", "23"),
        ("TaxPeriodEndDt", "2023-12"),
    ],
)
def test_a_malformed_identity_is_an_error(field, bad):
    doc = load_dict("990ez")
    header = doc["Return"]["ReturnHeader"]
    (header["Filer"] if field == "EIN" else header)[field] = bad
    with pytest.raises(ValidationError, match=field):
        FullFiling(**doc)


@pytest.mark.parametrize("path", FIXTURES, ids=lambda p: p.stem)
def test_a_return_without_the_form_it_names_is_an_error(path):
    """Otherwise every getter would say the filer reported nothing."""
    doc = xmltodict.parse(path.read_bytes())
    form = {
        "990": "IRS990",
        "990EZ": "IRS990EZ",
        "990PF": "IRS990PF",
        "990T": "IRS990T",
    }
    del doc["Return"]["ReturnData"][form[doc["Return"]["ReturnHeader"]["ReturnTypeCd"]]]
    with pytest.raises(ValidationError, match="there is no IRS990"):
        FullFiling(**doc)


def test_an_unknown_return_type_is_an_error():
    doc = load_dict("990ez")
    doc["Return"]["ReturnHeader"]["ReturnTypeCd"] = "1120"
    with pytest.raises(ValidationError, match="unsupported return type '1120'"):
        FullFiling(**doc)


# --- Real returns ----------------------------------------------------------------


def check_real_return(path) -> tuple[str, str | None]:
    """(form type, what is wrong); the form type is "" for other XML files."""
    content = Path(path).read_bytes()
    root = ET.fromstring(content)
    if root.tag.rsplit("}", 1)[-1] != "Return":
        return "", None
    expected = read_xml(content)
    form = expected["form_type"]
    try:
        filing = FullFiling(**xmltodict.parse(content))
    except ValidationError as e:
        return form, f"rejected: {e}"[:500]
    found = read_filing(filing)
    differ = [key for key in expected if expected[key] != found[key]]
    if differ:
        return form, f"getters differ from the XML: {differ}"
    bad = lost_or_untyped(content, filing)
    return form, f"lost, or not a float: {bad[:5]}" if bad else None


def test_every_real_return_parses_and_matches_its_xml(real_return_paths):
    paths = [str(p) for p in real_return_paths]
    # The largest first, so that one does not start when the rest have finished
    paths.sort(key=os.path.getsize, reverse=True)
    with ProcessPoolExecutor() as pool:
        results = list(pool.map(check_real_return, paths))
    forms = Counter(form for form, _ in results if form)
    print(f"\nreal returns checked: {dict(forms)}")
    assert forms, "none of the files is an IRS return"
    problems = [(p, wrong) for p, (_, wrong) in zip(paths, results) if wrong]
    assert not problems, f"{len(problems)} returns, for example {problems[:5]}"


def test_amounts_survive_a_sum():
    """What finding 10 was about: totals over rows are numbers, not nan or text."""
    rows = load("990_grantmaker").get_grant_recipients()
    assert math.isclose(sum(r.CashGrantAmt for r in rows), 5_075_000.0)
    assert sum(r.NonCashAssistanceAmt or 0 for r in rows) == 2_000_000.0
