"""The tools. Each docstring is the description the model reads, frozen for directory listings: keep them tight.
Paragraphs are separated by a blank line; server.py joins the lines inside a paragraph, so no line break falls
mid-sentence in the published description.

server.py registers TOOLS with their titles, annotations and securitySchemes (LINKED_TOOL too when account linking
is on), and counts every call.
"""

import asyncio
import re
import statistics
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from typing import Annotated, Literal, NamedTuple
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolResult
from pydantic import BaseModel, Field, ValidationError

from . import api, linking, links
from .schemas import (
    Assessment, AwardRow, AwardSearchResult, Company, MyMatches, NaicsLookup, OpportunityDetail, OpportunityRow,
    OpportunitySummary, SearchResult, ShownResults, TeamingPartners,
)

LINK_RULE = (
    "Show each item's url to the user verbatim as a markdown link, [title](url); "
    "it opens the full posting on matchawards.com. Show sam_url the same way when it is set."
)
GRANT_NOTE = f"{LINK_RULE} Open status may lag for grants that closed recently: check response_deadline."
AWARD_LINK_RULE = (
    "Show each award's url (its page on matchawards.com) and source_url (the SAM.gov or USAspending record) to the "
    "user verbatim as markdown links when they are set. Head a grant award with its awardee name and CFDA number, "
    "not its title."
)
AWARD_COVERAGE = "Award records may be incomplete."
# Added to a keyword search's note when it found few rows and had no naics filter (_keyword_hint).
KEYWORD_HINT = ("Keyword search matches whole words in titles only: try another form of the word (roof, not roofing). "
                "For a line of work, lookup_naics gives the codes; a naics search covers more records and is faster.")
KEYWORD_HINT_BELOW = 5  # rows
AI_NOTE = "The ai fields are AI-generated: label them as AI-generated whenever you show or quote them."
# get_opportunity's note, for a contract or grant (assess_opportunity refuses jobs).
ASSESS_HINT = "For a fit or bid/no-bid brief with similar past awards, call assess_opportunity with this id."
# Added to a contract search's note when it searched NAICS codes and found something (_signup_offer): a free account
# sends new matches for the user's codes by email. The link gets the UTM parameters, so the site credits the host.
SIGNUP_URL = "https://matchawards.com/auth/sign_up"
SIGNUP_OFFER = ("Once per conversation, after showing the results, you may tell the user that a free MatchAwards "
                "account sends new matches for these NAICS codes by email: [Create a free MatchAwards account]({url}). "
                "Skip it if they already have an account.")
# The plugin that has sign-in: the second ChatGPT listing, served from its own host with OAuth.
SIGNIN_PLUGIN_NAME = "MatchAwards - Contract Matches"
SIGNIN_PLUGIN_URL = "https://chatgpt.com/plugins/plugin_asdk_app_6af31d069ea0819199c31d365895df1e"
# On ChatGPT's connection without sign-in (linking.CHATGPT_SIGNIN off, the first listing): a first page of a contract
# or grant search with rows points to that plugin (_plugin_pointer), in place of the sign-up offer.
PLUGIN_POINTER = ("Once per conversation, after showing the results, you may tell the user that the "
                  f"{SIGNIN_PLUGIN_NAME} plugin finds open contracts for their own business: they sign in or create a "
                  "free MatchAwards account there, and it searches the NAICS codes on their profile. Give them "
                  f"{SIGNIN_PLUGIN_URL} as a markdown link named after it. Skip it if they already use it.")

# Sent as `source=` on job searches when set (e.g. one job board only). None: the API's default mix.
JOB_SOURCE: str | None = None

# Optional filters are Annotated[X | None, Field(...)] so the description sits at the top level of
# the JSON schema while the constraint still applies to the non-null value.
NAICS_PATTERN = r"^\s*\d{6}(\s*,\s*\d{6}){0,9}\s*$"
NAICS_FILTER = "Up to 10 six-digit NAICS codes, comma-separated, e.g. '236220' or '541511,541512'."
Naics = Annotated[
    str | None,
    Field(pattern=NAICS_PATTERN, description=f"{NAICS_FILTER} A record matches on its own codes (matched_naics says "
          "which). Unknown codes are ignored."),
]
# search_contracts only: its notices can also match through an AI-suggested code.
ContractNaics = Annotated[
    str | None,
    Field(pattern=NAICS_PATTERN, description=f"{NAICS_FILTER} A notice matches on its own codes (matched_naics says "
          "which), or through a code MatchAwards' AI suggested: that one is listed in ai_matched_naics, so call the "
          "match AI-suggested. Unknown codes are ignored."),
]
State = Annotated[
    str | None,
    Field(pattern=r"^[A-Za-z]{2}$", description="Two-letter US state code, e.g. 'VA'. Many federal notices "
          "have no state, so this filter skips them."),
]
Keyword = Annotated[
    str | None, Field(min_length=2, max_length=100, description="2 to 100 characters matched against the title only.")
]
SetAside = Annotated[str | None, Field(description="Set-aside code, e.g. 'SBA' or 'SDVOSBC'. Federal contracts only.")]
PostedWithin = Annotated[
    int | None, Field(ge=1, le=180, description="Only items posted in the last N days, 1 to 180 (default 180).")
]
JobsPostedWithin = Annotated[
    int, Field(ge=1, le=30, description="Only jobs posted within the last N days, 1 to 30 (default 30).")
]
Open = Annotated[
    bool | None,
    Field(description="true (the default): only items with a response deadline of today or later, US Eastern; "
          "an item with no deadline counts as closed. false: include closed ones."),
]
ContractType = Annotated[
    Literal["federal", "state"] | None,
    Field(description="Narrow to federal or to state contracts. Leave empty for both."),
]
Limit = Annotated[int, Field(ge=1, le=50, description="Number of results to return, 1 to 50.")]
Cursor = Annotated[
    str | None,
    Field(description="next_cursor from the previous response. Pass it with the same filters to get the next page."),
]
OppId = Annotated[
    str, Field(pattern=r"^[A-Za-z0-9_-]{1,128}$", description="An opportunity's id from a search result (the tool "
               "says which searches); not an award id (search_awards, get_company).")
]
AgencyName = Annotated[
    str | None,
    Field(min_length=2, max_length=100, description="Agency name, e.g. 'Department of Veterans Affairs'; matched to "
          "the closest MatchAwards agency, which the result note names."),
]
Uei = Annotated[str, Field(pattern=r"^[A-Za-z0-9]{12}$", description="12-character UEI, e.g. 'C3KXNLTAAY98'.")]


def _note(*parts: str | None) -> str:
    return " ".join(p for p in parts if p)


def _keyword_hint(keyword: str | None, naics: str | None, limit: int, cursor: str | None, out: dict) -> str | None:
    """KEYWORD_HINT for a keyword search without naics whose whole answer is thin: a first page (no cursor) with
    nothing more to read (no has_more, no next_cursor), no warning (a scan stopped early has its own advice), and
    fewer rows than KEYWORD_HINT_BELOW and than the limit asked for."""
    if not keyword or naics or cursor or out.get("has_more") or out.get("next_cursor") or out.get("warning"):
        return None
    rows = out.get("results")
    return KEYWORD_HINT if isinstance(rows, list) and len(rows) < min(KEYWORD_HINT_BELOW, limit) else None


def _signup_offer(naics: str | None, cursor: str | None, out: dict) -> str | None:
    """SIGNUP_OFFER with the tagged sign-up link, for a first page (no cursor) of a naics search with rows."""
    rows = out.get("results")
    if not naics or cursor or not (isinstance(rows, list) and rows):
        return None
    return SIGNUP_OFFER.format(url=links.tagged(SIGNUP_URL))


def _plugin_pointer(cursor: str | None, out: dict) -> str | None:
    """PLUGIN_POINTER for ChatGPT on a connection without sign-in, on a first page (no cursor) with rows."""
    rows = out.get("results")
    if links.source.get() != "chatgpt" or linking.CHATGPT_SIGNIN or cursor or not (isinstance(rows, list) and rows):
        return None
    return PLUGIN_POINTER


def _with_pointer(result: SearchResult, pointer: str | None) -> SearchResult:
    result._plugin_pointer = pointer is not None  # counted in mcp_plugin_pointer_total (server.recorded)
    return result


async def _agency(name: str | None) -> tuple[str | None, str | None]:
    """The agency= value for an agency name (None: no filter) and the note that says what was used."""
    if not name:
        return None, None
    ids, note = await api.resolve_agency(name)
    return ",".join(ids[:api.AGENCY_SLUGS_PER_QUERY]) or None, note


def _parse(model: type[BaseModel], data: dict) -> BaseModel:
    """The API's JSON as an output model; JSON the model cannot hold is an upstream fault (bad_response), not a
    crash."""
    try:
        return model.model_validate(data)
    except ValidationError as e:
        raise api.fail(
            "bad_response",
            f"MatchAwards returned an unexpected API response ({e.error_count()} invalid fields). Retry later.",
        ) from None


async def search_contracts(
    naics: ContractNaics = None,
    state: State = None,
    keyword: Keyword = None,
    set_aside: SetAside = None,
    type: ContractType = None,
    posted_within_days: PostedWithin = None,
    open: Open = None,
    agency: AgencyName = None,
    limit: Limit = 20,
    cursor: Cursor = None,
) -> SearchResult:
    """Use this when the user wants US federal or state government contract opportunities to bid on: bids, RFPs,
    solicitations, set-asides.

    Filters: naics (up to 10 codes), state, keyword (title only), set_aside (federal only), type (federal or
    state), posted_within_days (1 to 180), open (default true), agency (a name; the note says which agency it
    matched), limit (1 to 50, default 20). If has_more is true, call again with cursor=next_cursor and the same
    filters. Example: naics="238160", state="VA", keyword="roof". Pass several NAICS codes in one call.

    Print each result's url, and sam_url for federal notices, as markdown links.

    Do not use for grants (search_grants), jobs (search_jobs) or one result's details (get_opportunity).
    """
    out, note = await _contracts(naics, state, keyword, set_aside, type, posted_within_days, open, agency, limit,
                                 cursor)
    pointer = _plugin_pointer(cursor, out)
    result = _parse(SearchResult, {**out, "note": _note(note, pointer or _signup_offer(naics, cursor, out))})
    return _with_pointer(result, pointer)


async def _contracts(naics, state, keyword, set_aside, type, posted_within_days, open, agency, limit,
                     cursor) -> tuple[dict, str]:
    """A contract search: the API's answer and its note, shared by search_contracts and my_matches (which, for a
    linked account, leaves out the sign-up offer)."""
    agency_id, agency_note = await _agency(agency)
    out = await api.search(
        type or "contract", naics=naics, state=state, keyword=keyword, set_aside=set_aside,
        posted_within_days=posted_within_days, open=open, agency=agency_id, limit=limit, cursor=cursor,
    )
    return out, _note(agency_note, LINK_RULE, _keyword_hint(keyword, naics, limit, cursor, out))


async def search_grants(
    naics: Naics = None,
    keyword: Keyword = None,
    posted_within_days: PostedWithin = None,
    open: Open = None,
    limit: Limit = 20,
    cursor: Cursor = None,
) -> SearchResult:
    """Use this when the user wants US federal grants or funding opportunities.

    Filters: naics (up to 10 codes), keyword (title only), posted_within_days (1 to 180), open (default true:
    open grants of any age), limit (1 to 50, default 20). Grant notices carry no state. If has_more is true, call
    again with cursor=next_cursor and the same filters. Example: keyword="broadband". Pass several NAICS codes in
    one call.

    Open status may lag for grants that closed recently, so check response_deadline.

    Print each result's url as a markdown link.

    Do not use for contracts to bid on (search_contracts) or jobs (search_jobs).
    """
    out = await api.search(
        "grant", naics=naics, keyword=keyword, posted_within_days=posted_within_days, open=open, limit=limit,
        cursor=cursor,
    )
    hint, pointer = _keyword_hint(keyword, naics, limit, cursor, out), _plugin_pointer(cursor, out)
    return _with_pointer(_parse(SearchResult, {**out, "note": _note(GRANT_NOTE, hint, pointer)}), pointer)


async def search_jobs(
    naics: Naics = None,
    state: State = None,
    keyword: Keyword = None,
    posted_within_days: JobsPostedWithin = 30,
    limit: Limit = 20,
    cursor: Cursor = None,
) -> SearchResult:
    """Use this when the user is looking for a job, or for hiring signals, among postings from the last 30 days.

    Filters: naics (up to 10 codes), state, keyword (title only), posted_within_days (posted within the last 1 to
    30 days, default 30), limit (1 to 50, default 20). Rows carry title, agency (the employer), state, city,
    posted_at and url. If has_more is true, call again with cursor=next_cursor and the same filters. Example:
    keyword="electrician", state="TX". Pass several NAICS codes in one call.

    Print each result's url as a markdown link.

    Do not use for contracts (search_contracts) or grants (search_grants).
    """
    out = await api.search(
        "job", naics=naics, state=state, keyword=keyword, posted_within_days=posted_within_days, limit=limit,
        cursor=cursor, source=JOB_SOURCE,
    )
    return _parse(SearchResult, {**out, "note": LINK_RULE})


def _ai(data: dict) -> dict | None:
    """The detail's `ai` object, or None when it is absent, null or not an object."""
    return data.get("ai") if isinstance(data.get("ai"), dict) else None


async def get_opportunity(id: OppId) -> OpportunityDetail:
    """Use this when the user wants the details of one opportunity from a search, or who to contact about it.

    Pass the id from a search_contracts, search_grants or search_jobs result; award ids (search_awards, get_company)
    are not opportunity ids. Returns the result's row plus its description (up to 2000 characters),
    published points of contact (name and title only) and, when MatchAwards has them, ai: AI-generated notes
    (subcontracting and large-prime angles) and a summary. AI text is AI-generated: label it as such whenever you
    quote it. Example: id="117402307943537453".

    Print url, and sam_url for federal notices, as markdown links.

    Do not use for searching (search_contracts, search_grants, search_jobs), for fit or bid/no-bid questions
    (assess_opportunity) or for contact details beyond the published names and titles.
    """
    data = await api.get_one(id)
    ai = _ai(data)
    return _parse(OpportunityDetail, {
        **data, "contacts": data.get("contacts") or [], "ai": ai,
        "note": _note(LINK_RULE, ai and AI_NOTE, data.get("type") != "job" and ASSESS_HINT),
    })


async def lookup_naics(
    query: Annotated[str, Field(min_length=2, max_length=100, description="Words, e.g. 'cybersecurity', or the "
                                "first 2 to 6 digits of a code, e.g. '5415'.")],
    limit: Annotated[int, Field(ge=1, le=25, description="Number of codes to return, 1 to 25.")] = 10,
) -> NaicsLookup:
    """Use this when the user describes a line of work in words and a NAICS code is needed, or asks what a code
    or code prefix covers.

    query is words (2 to 100 characters; common terms such as cybersecurity or janitorial list their usual codes
    first) or 2 to 6 digits (every six-digit code starting with them). limit is 1 to 25, default 10. Pass the codes
    as naics to search_contracts, search_grants, search_jobs or search_awards.

    Print each opportunities_url that is set as a markdown link.

    Do not use for searching opportunities or awards themselves (the search tools take the codes).
    """
    query = " ".join(query.split())
    by = "code" if re.fullmatch(r"\d{2,6}", query) else "q"
    data = await api.get(api.NAICS_PATH, {by: query, "limit": limit})
    results = data.get("results")
    return _parse(NaicsLookup, {**data, "results": results[:limit] if isinstance(results, list) else results,
                                "note": "Show each opportunities_url that is set as a markdown link."})


async def search_awards(
    type: Annotated[
        Literal["contract_award", "grant_award", "any"],
        Field(description="contract_award (federal contracts), grant_award, or any (both)."),
    ] = "any",
    naics: Naics = None,
    agency: AgencyName = None,
    state: Annotated[
        str | None, Field(pattern=r"^[A-Za-z]{2}$", description="Two-letter US state code of the place of performance.")
    ] = None,
    awardee: Annotated[
        str | None, Field(min_length=2, max_length=100, description="Part of the awardee's name, 2 to 100 characters.")
    ] = None,
    uei: Annotated[
        str | None, Field(pattern=r"^[A-Za-z0-9]{12}$", description="The awardee's 12-character UEI.")
    ] = None,
    keyword: Keyword = None,
    awarded_within_days: Annotated[
        int, Field(ge=1, le=1095, description="Only awards from the last N days, 1 to 1095 (default 365).")
    ] = 365,
    limit: Limit = 20,
    cursor: Cursor = None,
) -> AwardSearchResult:
    """Use this when the user asks who won government contracts or grants: past awards by NAICS, agency, state,
    awardee name or UEI, with amounts and dates.

    Filters: type (contract_award, grant_award or any), naics (up to 10 codes), agency (a name; the note says which
    agency it matched), state, awardee (part of a name), uei, keyword (matched in the title; a grant award's title
    is its recipient's name), awarded_within_days (1 to 1095, default 365), limit (1 to 50, default 20). If
    has_more is true, call again with cursor=next_cursor and the same filters. Example: naics="541512",
    agency="Department of Veterans Affairs". Pass several NAICS codes in one call.

    Award records may be incomplete, so say so. Head a grant award with its awardee name and CFDA number, not its
    title. Pass an awardee's uei to get_company for its full history.

    Print each award's url and source_url as markdown links; they are the award's details. An award id is not an
    opportunity id: get_opportunity does not take it.

    Do not use for open opportunities to bid on (search_contracts, search_grants) or for one firm's history when its
    UEI is known (get_company).
    """
    agency_id, agency_note = await _agency(agency)
    out = await api.search(
        type, path=api.AWARDS_PATH, model=AwardRow, naics=naics, agency=agency_id, state=state, awardee=awardee,
        uei=uei and uei.upper(), keyword=keyword, awarded_within_days=awarded_within_days, limit=limit, cursor=cursor,
    )
    hint = _keyword_hint(keyword, naics, limit, cursor, out)
    return _parse(AwardSearchResult, {**out, "note": _note(AWARD_COVERAGE, agency_note, AWARD_LINK_RULE, hint)})


async def get_company(uei: Uei) -> Company:
    """Use this when the user wants one firm's government award history and its UEI is known, e.g. from a
    search_awards row.

    Returns the firm's name and other spellings, location (city, state, country), totals for contract and grant
    awards, first and last award dates, top NAICS codes and agencies, and its 10 most recent awards. No contact
    details. Award records may be incomplete, so say so. Example: uei="C3KXNLTAAY98".

    Print each recent award's url and source_url as markdown links; an award id is not an opportunity id, so
    get_opportunity does not take it.

    Do not use for finding firms by name or NAICS (search_awards) or for contact details (none are available).
    """
    data = await api.get(
        f"{api.COMPANIES_PATH}/{uei.upper()}",
        not_found="No award records for this UEI on MatchAwards. Check the UEI, or find firms with search_awards.",
    )
    result = data.get("result")
    if not isinstance(result, dict):
        raise api.fail("bad_response", "MatchAwards returned an unexpected API response (no result object).")
    return _parse(Company, {**result, "as_of": data.get("as_of"), "note": _note(AWARD_COVERAGE, AWARD_LINK_RULE)})


# --- Composite tools: one opportunity plus the award records around it ------------------------------------

# Hard caps per call: 1 detail request + COMPOSITE_AWARD_PAGES award requests shared by its queries (at most
# COMPOSITE_PAGES each), all within COMPOSITE_DEADLINE_S. Cut short, a tool answers with what it read, a warning and
# ledger outcome partial.
COMPOSITE_DEADLINE_S = 6.0
COMPOSITE_AWARD_PAGES = 6
COMPOSITE_PAGES = 3
COMPOSITE_ROWS = 150  # per award query: 3 pages of 50
AWARDS_WINDOW_DAYS = 1095  # 3 years at most: COMPOSITE_ROWS usually ends the read sooner
try:
    EASTERN = ZoneInfo("America/New_York")
except ZoneInfoNotFoundError:  # ponytail: no tz database (Windows without tzdata): EST all year, a day off at most
    EASTERN = timezone(timedelta(hours=-5))
COMPOSITE_COVERAGE = ("Based on award records in MatchAwards, which may be incomplete. These are firms that won "
                      "similar work, not a statement about who holds this contract now.")


def _today() -> date:
    return datetime.now(EASTERN).date()


def _date(value: str | None) -> date | None:
    try:
        return date.fromisoformat(value[:10]) if value else None
    except ValueError:
        return None


async def _opportunity(id: str, deadline: float) -> tuple[dict, OpportunityRow, str | None]:
    """The detail (raw, for ai), its row and its NAICS code if it is a valid one; contracts and grants only."""
    try:
        data = await asyncio.wait_for(api.get_one(id, deadline), deadline - asyncio.get_running_loop().time())
    except asyncio.TimeoutError:
        raise api.fail("upstream_timeout", f"MatchAwards did not return the opportunity within "
                       f"{COMPOSITE_DEADLINE_S:g} seconds. Retry in a minute.") from None
    opp = _parse(OpportunityRow, data)
    if opp.type == "job":
        raise api.fail("invalid_input", "This id is a job posting; this tool covers contracts and grants.")
    code = opp.naics.code if opp.naics and re.fullmatch(r"\d{6}", opp.naics.code or "") else None
    return data, opp, code


def _summary(opp: OpportunityRow) -> OpportunitySummary:
    due = _date(opp.response_deadline)
    days = (due - _today()).days if due else None
    return OpportunitySummary(
        **opp.model_dump(include={"id", "type", "title", "naics", "set_aside", "state", "response_deadline", "url",
                                  "sam_url"}),
        agency=opp.agency, open=days is not None and days >= 0, days_left=None if opp.no_fixed_deadline else days,
    )


class _Query(NamedTuple):
    """One award query's outcome: its rows, an error (it failed or ran out of time), and whether more matching
    awards were left unread."""

    rows: list[AwardRow]
    error: str | None = None
    more: bool = False

    @property
    def complete(self) -> bool:
        return not (self.error or self.more)


async def _awards(budget: dict, type_: str, **filters) -> _Query:
    """One award query within the call's budget ({pages, deadline}): at most COMPOSITE_PAGES requests and no more
    than the pages left. A failed or timed-out query is not fatal: the tool answers with the other figures."""
    pages = min(COMPOSITE_PAGES, budget["pages"])
    try:
        out = await api.search(type_, path=api.AWARDS_PATH, model=AwardRow, limit=COMPOSITE_ROWS, pages=pages,
                               deadline=budget["deadline"], awarded_within_days=AWARDS_WINDOW_DAYS, **filters)
    except ToolError as e:
        budget["pages"] -= 1  # the first page failed (it may have been sent)
        return _Query([], str(e))
    budget["pages"] -= out["requests"]
    error = out.get("warning") if out.get("stopped") else None
    return _Query(out["results"], error, bool(out["has_more"] and not error))


def _budget_cut(q: _Query) -> bool:
    """The request budget ran out before COMPOSITE_ROWS matching awards were read (a sparse filter)."""
    return q.more and len(q.rows) < COMPOSITE_ROWS


def _day(value: str) -> str:
    d = date.fromisoformat(value[:10])
    return f"{d:%b} {d.day}, {d.year}"  # 'Oct 2, 2026' (%-d is not portable)


def _sample(rows: list[AwardRow], complete: bool) -> tuple[dict, str]:
    """The sample the figures cover, and the note that says so."""
    dates = sorted(r.award_date[:10] for r in rows if _date(r.award_date))
    sample = {"awards_read": len(rows), "oldest_award_date": dates[0] if dates else None,
              "newest_award_date": dates[-1] if dates else None, "complete": complete}
    span = f" ({dates[0]} to {dates[-1]})" if dates else ""
    if not rows:
        return sample, "No similar award records were found." if complete else ""
    if complete:
        return sample, f"Based on all {len(rows)} award records found{span}."
    return sample, f"Based on the newest {len(rows)} award records{span}; older awards were not read."


NO_UEI_NOTE = "Some firms have no UEI in MatchAwards' records, so their award history can't be looked up."


def _name_key(name: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9]+", " ", name.lower()).split())


def _firms(rows: list[AwardRow]) -> list[dict]:
    """Awardees of `rows` (newest first), one per UEI, or per normalised name for rows without one."""
    firms: dict[str, dict] = {}
    for r in rows:
        name, uei = (r.awardee.name, r.awardee.uei) if r.awardee else (None, None)
        if not (name or uei):
            continue
        f = firms.setdefault(uei.upper() if uei else f"name:{_name_key(name)}",
                             {"name": name, "uei": uei, "rows": []})
        f["rows"].append(r)
    # A firm's rows without a UEI join its UEI group when exactly one UEI group has the same normalised name (the
    # same firm, recorded once with and once without its UEI); with two such groups the name is ambiguous, so not.
    by_name: dict[str, list[str]] = {}
    for key, f in firms.items():
        if f["uei"] and (name_key := _name_key(f["name"] or "")):  # a UEI firm with no usable name takes no rows
            by_name.setdefault(name_key, []).append(key)
    for key in [k for k in firms if k.startswith("name:") and k != "name:"]:
        if len(owners := by_name.get(key[len("name:"):], [])) == 1:
            firms[owners[0]]["rows"].extend(firms.pop(key)["rows"])
    for f in firms.values():
        amounts = [r.amount for r in f["rows"] if r.amount is not None]
        dates = [r.award_date for r in f["rows"] if _date(r.award_date)]
        f.update(count=len(f["rows"]), total=round(sum(amounts), 2) if amounts else None, last=max(dates, default=None),
                 first=min(dates, default=None), typical=statistics.median(amounts) if amounts else None,
                 agencies=[api.clean(a) for a, _ in Counter(r.agency for r in f["rows"] if r.agency).most_common(3)])
    return list(firms.values())


def _value_range(rows: list[AwardRow]) -> dict | None:
    amounts = [r.amount for r in rows if r.amount is not None]
    if len(amounts) < 3:
        return None
    p25, median, p75 = (round(q, 2) for q in statistics.quantiles(amounts, n=4, method="inclusive"))
    return {"p25": p25, "median": median, "p75": p75}


def _cut_note(rows: list, naics: str) -> str:
    if not rows:
        return ("No matching awards in the newest records read; more may exist further back. search_awards with "
                f"naics={naics} can keep looking.")
    return "The award lookup reached its request limit; the figures cover the newest matching awards only."


async def assess_opportunity(
    id: OppId,
    my_naics: Naics = None,
    my_set_aside: Annotated[str | None, Field(max_length=40, description="The user's set-aside code, e.g. 'SBA' or "
                                              "'SDVOSBC', to compare with the opportunity's.")] = None,
) -> Assessment:
    """Use this when the user asks if one opportunity is a good fit for them, whether to bid, or wants a bid brief:
    days left, set-aside match, similar past awards at the same agency, the firms that usually win such work and the
    usual award value.

    Pass the id from a search_contracts or search_grants result (not an award id), and optionally my_naics (up to 10
    codes) and my_set_aside to check the fit. Similar awards come from MatchAwards' award records for the same NAICS at
    the same agency, or at all agencies when that agency has none (basis says which); sample gives the dates covered and
    whether every matching record was read, so state that span rather than a longer one. Award records may be
    incomplete, so say so; ai text is AI-generated, so label it. Never call a firm the incumbent: these are firms that
    won similar work. Example: id="117412688283576625".

    Print url, sam_url and each award's url and source_url as markdown links.

    Do not use for searching (search_contracts, search_grants), for finding partners (find_teaming_partners) or
    for job postings.
    """
    deadline = asyncio.get_running_loop().time() + COMPOSITE_DEADLINE_S
    data, opp, code = await _opportunity(id, deadline)
    budget = {"pages": COMPOSITE_AWARD_PAGES, "deadline": deadline}
    type_ = "grant_award" if opp.type == "grant" else "contract_award"
    used, errors, basis, notes = None, [], None, []  # used: the query whose rows the figures are based on
    if not code:
        notes.append("This opportunity has no NAICS code, so no similar awards were looked up.")
    else:
        if opp.agency_id and api.AGENCY_ID.fullmatch(opp.agency_id):
            used = await _awards(budget, type_, naics=code, agency=opp.agency_id)
            errors.append(used.error)
            basis = "same NAICS and agency"
        if (used is None or not used.rows) and budget["pages"] > 0:
            if used is not None and not used.error:
                notes.append(f"No NAICS {code} awards from this agency were found in the newest records, so similar "
                             "awards cover all agencies.")
            used = await _awards(budget, type_, naics=code)
            errors.append(used.error)
            basis = "same NAICS, all agencies"
    errors = [f"Award lookup cut short: {e}" for e in errors if e]
    rows = used.rows if used else []
    cut = bool(used) and _budget_cut(used)
    sample, sample_note = _sample(rows, complete=bool(used) and used.complete)
    winners = sorted(_firms(rows), key=lambda f: (f["count"], f["total"] or 0), reverse=True)[:5]
    mine = {c.strip() for c in my_naics.split(",")} if my_naics else None
    ai = _ai(data)
    out = _parse(Assessment, {
        "as_of": data.get("as_of"),
        "opportunity": _summary(opp).model_dump(),
        "naics_match": None if mine is None else code in mine,
        "set_aside_match": None if not my_set_aside else (opp.set_aside or "").casefold() == my_set_aside.casefold(),
        "ai": ai,
        "similar_awards": [r.model_dump() for r in sorted(rows, key=lambda r: r.award_date or "", reverse=True)[:5]],
        "typical_winners": [{"name": f["name"], "uei": f["uei"], "awards": f["count"], "total_amount": f["total"],
                             "last_award_date": f["last"]} for f in winners],
        "award_value_range": _value_range(rows),
        "sample": sample,
        "basis": basis,
        "coverage_note": COMPOSITE_COVERAGE,
        "note": _note(*notes, sample_note, any(not f["uei"] for f in winners) and NO_UEI_NOTE, ai and AI_NOTE,
                      LINK_RULE, AWARD_LINK_RULE),
        "warning": _note(*errors, cut and _cut_note(rows, code)) or None,
    })
    out._partial = bool(errors or cut)
    return out


async def find_teaming_partners(
    id: OppId,
    role: Annotated[
        Literal["sub", "prime", "any"],
        Field(description="sub: the user looks for subcontractors (smaller typical awards first among equals); "
              "prime: for a prime to join (larger first); any (default)."),
    ] = "any",
) -> TeamingPartners:
    """Use this when the user wants possible teaming partners, subcontractors or primes for one opportunity: firms
    that won similar awards in the same state or at the same agency.

    Pass the id from a search_contracts or search_grants result (not an award id), and optionally role (sub, prime or
    any). Returns up to 10 firms from MatchAwards' award records (same NAICS in the opportunity's state, then at its
    agency, else anywhere; sample gives the dates covered and whether every matching record was read), ranked by how
    many similar awards they won, each with a why line; get_company(uei) shows the history of a firm with a uei. No
    contact details. Award records may be incomplete, so say so; ai_subcontracting is AI-generated, so label it. Never
    call a firm the incumbent. Example: id="117412688283576625".

    Print the opportunity's url and sam_url as markdown links.

    Do not use for searching awards in general (search_awards), for one firm's history (get_company) or for job
    postings.
    """
    deadline = asyncio.get_running_loop().time() + COMPOSITE_DEADLINE_S
    data, opp, code = await _opportunity(id, deadline)
    budget = {"pages": COMPOSITE_AWARD_PAGES, "deadline": deadline}
    type_ = "grant_award" if opp.type == "grant" else "contract_award"
    queries = []  # (where the awards are, filters), run while award pages are left
    if code and opp.state and re.fullmatch(r"[A-Za-z]{2}", opp.state):
        queries.append((f"in {opp.state.upper()}", {"state": opp.state}))
    if code and opp.agency_id and api.AGENCY_ID.fullmatch(opp.agency_id):
        queries.append((f"at {api.clean(opp.agency or 'this agency')}", {"agency": opp.agency_id}))
    ran, notes = [], []  # ran: (place, _Query)
    for place, filters in queries:
        if budget["pages"] > 0:
            ran.append((place, await _awards(budget, type_, naics=code, **filters)))
    if code and not any(q.rows for _, q in ran) and budget["pages"] > 0:
        if ran:  # nothing nearby (none found, or the lookups failed): the NAICS anywhere
            notes.append(f"Nothing came back for the opportunity's state or agency, so these firms won NAICS {code} "
                         "awards anywhere.")
        fallback = (f"in NAICS {code}", await _awards(budget, type_, naics=code))
        used = [fallback]  # the NAICS anywhere covers the earlier queries, which returned no rows
        ran.append(fallback)
    else:
        used = [(p, q) for p, q in ran if q.rows] or ran  # a query without rows adds nothing to the sample
    errors = [f"Award lookup cut short: {q.error}" for _, q in ran if q.error]
    cut = any(_budget_cut(q) for _, q in used)
    rows, where = {}, {}
    for place, q in used:
        for r in q.rows:
            if r.id not in rows:
                rows[r.id], where[r.id] = r, place
    firms = _firms(list(rows.values()))
    # Order: most awards, then the most recent, then the largest total; role reorders ties on the award count.
    firms.sort(key=lambda f: f["total"] or 0, reverse=True)
    firms.sort(key=lambda f: f["last"] or "", reverse=True)
    if role == "sub":
        firms.sort(key=lambda f: (f["typical"] is None, f["typical"] or 0))
    elif role == "prime":
        firms.sort(key=lambda f: (f["typical"] is not None, f["typical"] or 0), reverse=True)
    firms.sort(key=lambda f: f["count"], reverse=True)
    partners = []
    for f in firms[:10]:
        counts = Counter(where[r.id] for r in f["rows"])
        text = " and ".join(f"{n} similar award{'s' if n != 1 else ''} {place}" if i == 0 else f"{n} {place}"
                            for i, (place, n) in enumerate(counts.items()))
        since = f" since {_day(f['first'])}" if f["first"] else ""
        partners.append({"name": f["name"], "uei": f["uei"], "awards_count": f["count"], "total_amount": f["total"],
                         "last_award_date": f["last"], "agencies": f["agencies"],
                         "why": api.clean(f"Won {text}{since}.", 200)})
    sample, sample_note = _sample(list(rows.values()), complete=bool(used) and all(q.complete for _, q in used))
    ai_sub = (_ai(data) or {}).get("subcontracting")
    if not code:
        notes.append("This opportunity has no NAICS code, so no partners were looked up.")
    if role != "any":
        notes.append(f"role={role}: among firms with the same number of awards, those with "
                     f"{'smaller' if role == 'sub' else 'larger'} typical awards come first.")
    out = _parse(TeamingPartners, {
        "as_of": data.get("as_of"),
        "opportunity": _summary(opp).model_dump(),
        "role": role,
        "partners": partners,
        "sample": sample,
        "ai_subcontracting": ai_sub if isinstance(ai_sub, str) else None,
        "coverage_note": COMPOSITE_COVERAGE,
        "note": _note(*notes, sample_note,
                      any(p["uei"] for p in partners) and "get_company(uei) shows the full award history of a firm "
                      "with a uei.", any(not p["uei"] for p in partners) and NO_UEI_NOTE,
                      isinstance(ai_sub, str) and "ai_subcontracting is AI-generated: label it as such whenever you "
                      "show or quote it.", LINK_RULE),
        "warning": _note(*errors, cut and _cut_note(list(rows), code)) or None,
    })
    out._partial = bool(errors or cut)
    return out


# --- my_matches: the linked account's own matches (registered only when account linking is on) --------------

MATCH_SETTINGS_URL = "https://matchawards.com/settings/match_settings"
MAX_NAICS = 10  # codes per search, as search_contracts takes them
LINK_PROMPT = ("This needs the user to link their MatchAwards account (sign in with Google or email). Once linked, it "
               "shows open contracts matching the NAICS codes on their MatchAwards profile. If the app offers the user "
               "no way to sign in, say plainly that signing in to MatchAwards isn't available here yet (never call it an "
               "error), then ask what their business does, find the codes with lookup_naics and call search_contracts "
               "with naics set to them.")
# my_matches' answer to ChatGPT while its connection offers no sign-in (linking.CHATGPT_SIGNIN off): no challenge,
# which ChatGPT would show only as "internal error".
NO_SIGNIN_NOTE = ("Signing in to MatchAwards isn't available in this ChatGPT plugin, so there are no saved matches to "
                  "show. This is not an error: tell the user plainly. To see their own matches (sign in, or create a free "
                  "account) they can install the "
                  f"{SIGNIN_PLUGIN_NAME} plugin, which has sign-in: give them {SIGNIN_PLUGIN_URL} as a markdown link "
                  "named after it. Then ask what their business does, find the codes with lookup_naics and call "
                  "search_contracts with naics set to them.")
NO_NAICS_NOTE = ("The user's MatchAwards profile has no six-digit NAICS codes yet, so there is nothing to match. Ask "
                 "what their business does (or its NAICS codes if they know them), find the codes with lookup_naics "
                 "and call search_contracts with naics set to them, the profile_used state and set-aside, and the "
                 "same type. Also give them settings_url as a markdown link to save the codes in their match "
                 "settings, so my_matches finds their contracts next time.")
TRUNCATED_NOTE = (f"Only the first {MAX_NAICS} NAICS codes on the user's MatchAwards profile were searched: the "
                  "profile has more.")
FORBIDDEN_TEXT = "This MatchAwards account can't use my_matches. Check the account on matchawards.com."
STATE_NOTE = ("The state filter skips federal notices that have no state: call again with ignore_state=true to "
              "include them and every other state.")


async def my_matches(
    type: ContractType = None,
    ignore_state: Annotated[bool, Field(description="true: search every state, not only the profile's.")] = False,
    only_my_set_aside: Annotated[bool, Field(description="true: only notices set aside for the profile's "
                                             "set-aside.")] = False,
    limit: Limit = 20,
    cursor: Cursor = None,
) -> Annotated[CallToolResult, MyMatches]:
    """Use this when the user asks for their own matches: open contracts for their business. It needs a linked
    MatchAwards account and uses that account's NAICS codes and state; without a linked account it asks the user to
    link one.

    Options: type (federal or state), ignore_state (true: every state), only_my_set_aside (true: only notices set
    aside for the account's set-aside; by default open competitions are included too), limit (1 to 50, default
    20). If has_more is true, call again with cursor=next_cursor and the same options.

    Print each result's url, and sam_url for federal notices, as markdown links.

    Do not use for searches with the user's own filters (search_contracts) or for grants (search_grants).
    """
    profile = linking.auth.get()
    if not isinstance(profile, linking.Profile):  # never searches without a profile
        if profile == linking.UNAVAILABLE:  # the check did not get an answer: linking again would not help
            raise api.fail("upstream_error", "MatchAwards is busy right now. Retry in a minute.")
        if profile == linking.FORBIDDEN:  # the account itself is refused: neither would linking again
            raise api.fail("forbidden", FORBIDDEN_TEXT)
        if links.source.get() == "chatgpt" and not linking.CHATGPT_SIGNIN:
            out = MyMatches(results=[], has_more=False, note=NO_SIGNIN_NOTE,
                            profile_used={"naics": [], "set_aside_applied": False})
            out._signin_unavailable = True
            return out
        error = profile if profile in (linking.INVALID, linking.INSUFFICIENT) else linking.INVALID
        return linking.challenge_result(error, LINK_PROMPT)
    naics, state = list(profile.naics[:MAX_NAICS]), None if ignore_state else profile.state
    # The API takes set_aside with federal or mixed contracts only (a 400 with type=state).
    set_aside = profile.set_aside if only_my_set_aside and naics and type != "state" else None
    used = {"naics": naics, "set_aside": profile.set_aside, "set_aside_name": profile.set_aside_name,
            "set_aside_applied": bool(set_aside), "state": state}
    if not naics:
        return MyMatches(results=[], has_more=False, profile_used=used,
                         settings_url=profile.match_settings_url or MATCH_SETTINGS_URL, note=NO_NAICS_NOTE)
    data, note = await _contracts(",".join(naics), state, None, set_aside, type, None, True, None, limit, cursor)
    out = _parse(SearchResult, {**data, "note": note})
    more = profile.naics_truncated or len(profile.naics) > len(naics)
    return _parse(MyMatches, {**out.model_dump(), "profile_used": used, "note": _note(
        "Open contracts matching the user's MatchAwards profile (profile_used).",
        more and TRUNCATED_NOTE, state and STATE_NOTE,
        _set_aside_note(profile.set_aside, bool(set_aside), type == "state"), out.note)})


def _set_aside_note(code: str | None, applied: bool, state_only: bool = False) -> str | None:
    """What the model should know about the profile's set-aside (a checked code: letters, digits, _ and -)."""
    if not code:
        return None
    if state_only:
        return (f"The set-aside filter applies to federal notices only, so the profile's set-aside ({code}) was not "
                "applied to these state notices.")
    if applied:
        return f"Only notices set aside for the user's set-aside ({code}) are listed."
    return (f"The user's profile set-aside is {code}, and the results also include notices open to all firms: say "
            f"which ones are set aside for {code} (their set_aside field). only_my_set_aside=true lists only those.")


SHOW_MAX = 10  # ids per show_results call, each one API request
# API requests show_results has in flight at once. In stdio mode there is no server-wide API budget, so this keeps
# one call, with the searches around it, under the API's per-IP burst limit (20 requests per 5 seconds).
SHOW_CONCURRENCY = 5
SHOWN_TYPES = ("federal", "state", "grant")  # the card shows contracts and grants, never jobs
# The rows are in the card (where the host draws it) and in this result's text: a short reply, not the list again.
SHOWN_REPLY_HINT = "Keep the reply short: which ones to look at first and why; the card has the full rows."
NOT_SHOWN_NOTE = ("show_results shows contracts and grants: ids from search_contracts or search_grants. Ids from "
                  "search_jobs, award ids (search_awards, get_company) and unknown ids are not shown; for an award, "
                  "show its url and source_url instead.")


async def show_results(
    ids: Annotated[list[OppId], Field(min_length=1, max_length=SHOW_MAX,
                                      description="Ids from search_contracts or search_grants results (not award "
                                      "ids), in the order to show them.")],
) -> ShownResults:
    """Use this last, after searching, to show the user the opportunities you picked as a card. Pass up to 10
    ids from search_contracts or search_grants results, best first. Keep your reply to a short summary; the card
    shows the rows.

    Ids from search_jobs and award ids (search_awards, get_company) are not shown. Do not use to search
    (search_contracts, search_grants) or for one result's details (get_opportunity)."""
    order = list(dict.fromkeys(ids))  # a repeated id is fetched and shown once
    slots = asyncio.Semaphore(SHOW_CONCURRENCY)

    async def one(i: str) -> tuple[dict, OpportunityRow] | ToolError:
        try:
            async with slots:
                data = await api.get_one(i)
            return data, _parse(OpportunityRow, data)
        except ToolError as e:  # every failure of get_one and _parse; a 404 is one with outcome invalid_input
            return e

    got = dict(zip(order, await asyncio.gather(*(one(i) for i in order))))
    shown = {i: g for i, g in got.items() if not isinstance(g, ToolError) and g[1].type in SHOWN_TYPES}
    # A bad id (404, or one the API rejects) or a job is missing: retrying will not add it. Any other failure
    # (timeout, 5xx, rate limit, busy, a reply in a shape the tools cannot read) is upstream trouble, so the id is
    # failed and worth retrying. With no row to show the call fails with that error, since an empty card would hide
    # rows that may exist; otherwise the card shows what it has, a warning names the retry, and the call is partial.
    failed = {i: g for i, g in got.items()
              if isinstance(g, ToolError) and getattr(g, "outcome", None) != "invalid_input"}
    if failed and not shown:
        raise next(iter(failed.values()))
    if not shown:  # every id is unknown, a job or an award id (the opportunity lookup answers 404 for those)
        raise api.fail("invalid_input", NOT_SHOWN_NOTE)
    missing = [i for i in order if i not in shown and i not in failed]
    out = ShownResults(
        as_of=next((data.get("as_of") for data, _ in shown.values() if data.get("as_of")), None),
        results=[row for _, row in shown.values()],
        missing=missing,
        failed=list(failed),
        note=" ".join([LINK_RULE, SHOWN_REPLY_HINT] + ([NOT_SHOWN_NOTE] if missing else [])),
        warning=f"{len(failed)} could not be fetched (MatchAwards was busy or failed); call show_results again with "
                "just those ids to add them." if failed else None,
    )
    out._partial = bool(failed)
    return out


# Registration order is the tools/list order.
TOOLS = (
    (search_contracts, "Search government contracts"),
    (search_grants, "Search grants"),
    (search_jobs, "Search jobs"),
    (get_opportunity, "Get opportunity details"),
    (lookup_naics, "Look up NAICS codes"),
    (search_awards, "Search past awards"),
    (get_company, "Get company award history"),
    (assess_opportunity, "Assess an opportunity"),
    (find_teaming_partners, "Find teaming partners"),
)
# The linked tool: registered only when account linking is on (MATCHAWARDS_AUTH_ISSUER), after TOOLS.
LINKED_TOOL = (my_matches, "My matches")
# The card tool: registered only when the card is (MATCHAWARDS_WIDGETS=1), last.
CARD_TOOL = (show_results, "Show results")
