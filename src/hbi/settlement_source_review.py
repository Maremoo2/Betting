"""Independent, no-write evidence contract for official Winner settlement.

Does not settle a ticket, write P&L, make a refund assumption or submit a bet.
It mirrors conservative preconditions in src/hbi/nightly.py, with separate
source-authenticity gate and explicit reasons to investigate provider retries.
"""
from __future__ import annotations

import argparse
import json
import math
import re
from pathlib import Path


def positive_number(value):
    try:
        if value is None or isinstance(value,bool):return None
        n=float(value)
        return n if math.isfinite(n) and n > 0 else None
    except (ValueError,TypeError,OverflowError):return None


def number_set(rows):
    if not isinstance(rows, list) or not rows:
        return None
    result = set()
    for row in rows:
        if not isinstance(row, dict):
            return None
        n = row.get("startNumber")
        if type(n) is not int or n <= 0 or str(n) in result:
            return None
        result.add(str(n))
    return result


def scratch_set(body, number):
    rows = body.get(str(number))
    if not isinstance(rows, list):
        return None
    values = set()
    for row in rows:
        n = row.get("startNumber") if isinstance(row, dict) else row
        if type(n) is not int or n <= 0 or str(n) in values:
            return None
        values.add(str(n))
    return values


def physical_gate(*, ticket, race, listed, frozen, bodies, cached):
    """Require conservative field/result binding; never infer missing scratches."""
    blockers = []
    key, no = ticket["provider_raceday_key"], race["race_no"]
    if ticket["race_id"] != f"RIKSTOTO:{key}:{no}" or key[-10:] != race["race_date"]:
        blockers.append("PHYSICAL_RACE_MISMATCH")
    if any(bodies.get(k) is None for k in ("complete", "day", "starts", "scratched")):
        return blockers + ["ORIGINAL_SOURCE_UNAVAILABLE"]
    rows = bodies["starts"].get(str(no))
    all_numbers = number_set(rows)
    if all_numbers is None or all_numbers != set(listed):
        return blockers + ["ORIGINAL_FIELD_MISMATCH"]
    if any(
        row.get("horseName") != listed[str(row["startNumber"])]
        or type(row.get("isScratched")) is not bool
        for row in rows
    ):
        return blockers + ["ORIGINAL_RUNNER_NAME_OR_SCRATCH_UNVERIFIED"]
    scratched = {str(row["startNumber"]) for row in rows if row["isScratched"]}
    explicit = scratch_set(bodies["scratched"], no)
    if explicit is None or explicit != scratched:
        blockers.append("SCRATCH_SOURCE_UNKNOWN_OR_CONFLICT")
    if all_numbers - scratched != frozen:
        blockers.append("ACTIVE_FIELD_CHANGED_FROM_FREEZE")
    selection = str(json.loads(ticket["selections_json"])[0])
    if selection in scratched or selection not in frozen:
        blockers.append("SELECTED_PARTICIPATION_NOT_VERIFIED")
    complete = bodies["complete"]
    result_rows = complete.get("results")
    numbers = number_set(result_rows)
    if numbers not in (all_numbers, all_numbers - scratched):
        blockers.append("COMPLETE_RESULT_FIELD_MISMATCH")
    if complete.get("isComplete") is not True:
        blockers.append("OFFICIAL_RESULT_NOT_COMPLETE")
    winners = [
        str(row["startNumber"]) for row in (result_rows or [])
        if isinstance(row, dict) and row.get("place") == 1 and "startNumber" in row
    ]
    if len(winners) != 1 or winners[0] != cached:
        blockers.append("OFFICIAL_WINNER_MISMATCH_OR_AMBIGUOUS")
    if len(winners) == 1:
        try:
            payout = bodies["day"]["finalOdds"]["winOdds"][str(no)]
            entry = payout[winners[0]]
            value = entry.get("odds")
            if (entry.get("payoutStatus") != "Dividends" or isinstance(value, bool)
                    or not math.isfinite(float(value)) or float(value) <= 0):
                blockers.append("WINNING_DIVIDEND_UNVERIFIED")
            price = (payout.get(selection) or {}).get("odds")
            if price is not None and (
                isinstance(price, bool) or not math.isfinite(float(price)) or float(price) <= 0
            ):
                blockers.append("SELECTED_FINAL_PRICE_INVALID")
        except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
            blockers.append("WINNING_DIVIDEND_UNVERIFIED")
    return blockers


def no_auto_g1_candidate(row):
    """Exact literal documented by DNT result labels, not a generic g-code parser."""
    return (
        isinstance(row, dict)
        and type(row.get("place")) is int and row["place"] == 0
        and row.get("kmTime") == "g1 a"
        and positive_number(row.get("odds")) is not None
        and row.get("scratched") is not True
    )


def no_auto_g1_context(ticket, race):
    key, number = ticket.get("provider_raceday_key"), race.get("race_no")
    return (
        ticket.get("provider") == "rikstoto" and ticket.get("product") == "V"
        and race.get("country") == "NO" and race.get("discipline") == "trot"
        and race.get("start_method") == "Auto"
        and isinstance(key, str)
        and re.fullmatch(r"[A-Z0-9]+_NR_\d{4}-\d{2}-\d{2}", key) is not None
        and type(number) is int and number > 0
        and ticket.get("race_id") == f"RIKSTOTO:{key}:{number}"
        and key[-10:] == race.get("race_date")
    )


def assess_winner_settlement(*, ticket, complete, raceday, cached_winner=None,
                             source_attested=False, reviewed_no_auto_g1=False):
    response={'schema':'WIN_SETTLEMENT_EVIDENCE_REVIEW_V1','read_only':True,
              'ticket_id':ticket.get('ticket_id'), 'decision_status':ticket.get('status'),
              'source_attested':bool(source_attested), 'eligible_for_bookkeeping':False,
              'structurally_settlement_ready':False,
              'reasons':[],'winning_result':None,'gross_return_recommendation':None}
    reasons=response['reasons']
    if ticket.get('product')!='V':reasons.append('UNSUPPORTED_PRODUCT')
    try:
        chosen=json.loads(ticket.get('selections_json') or 'null')
    except (TypeError,ValueError,json.JSONDecodeError):chosen=None
    if not isinstance(chosen,list) or len(chosen)!=1:
        reasons.append('INVALID_SELECTIONS');return response
    selection=str(chosen[0]);response['selected']=selection
    if not isinstance(complete,dict) or not isinstance(raceday,dict):
        reasons.append('MISSING_ORIGINAL_OFFICIAL_SOURCE_PAYLOADS');return response
    if complete.get('isComplete') is not True:
        reasons.append('OFFICIAL_RESULT_NOT_COMPLETE');return response
    rows=complete.get('results')
    if not isinstance(rows,list) or not rows:
        reasons.append('OFFICIAL_RUNNER_RESULT_ROWS_MISSING');return response
    places={}
    for row in rows:
        if not isinstance(row,dict) or row.get('startNumber') is None or row.get('place') is None:
            reasons.append('AMBIGUOUS_OFFICIAL_ROW');return response
        key=str(row['startNumber'])
        place=row['place']
        if type(place) is not int or place<0 or key in places:
            reasons.append('DUPLICATE_OR_INVALID_FINISH');return response
        places[key]=(place,row)
    if selection not in places:
        reasons.append('TICKET_SELECTION_ABSENT_FROM_OFFICIAL_FIELD');return response
    winners=[k for k,(place,_) in places.items() if place==1]
    if len(winners)!=1:
        reasons.append('OFFICIAL_WINNER_AMBIGUOUS');return response
    winner=winners[0]
    response['winning_result']=winner
    if cached_winner is not None and str(cached_winner)!=winner:
        reasons.append('CACHED_WINNER_DISAGREES_WITH_RAW_SOURCE');return response
    finish,selrow=places[selection]
    scoped_g1 = source_attested and reviewed_no_auto_g1 and no_auto_g1_candidate(selrow)
    if finish==0 and not ((selrow.get('kmTime')=='Dsk' and positive_number(selrow.get('odds')) is not None) or scoped_g1):
        reasons.append('ZERO_FINISH_NOT_PROVEN_DISQUALIFIED_PARTICIPANT');return response
    day_key=ticket.get('provider_raceday_key')
    race_number=ticket.get('race_number')
    if day_key is None or race_number is None:
        reasons.append('MISSING_RACEDAY_OR_RACE_NUMBER');return response
    try:
        payout=raceday['finalOdds']['winOdds'][str(race_number)][winner]
        if payout.get('payoutStatus')!='Dividends' or positive_number(payout.get('odds')) is None:
            reasons.append('WINNING_DIVIDEND_NOT_CONFIRMED');return response
    except (KeyError,TypeError,AttributeError):
        reasons.append('WINNING_DIVIDEND_MISSING');return response
    if finish==1:
        response['gross_return_recommendation']='STAKE_TIMES_VERIFIED_WIN_DIVIDEND'
    else:
        response['gross_return_recommendation']='ZERO_IF_OFFICIAL_SOURCES_ATTESTED'
    if not source_attested:
        reasons.append('SOURCE_AUTHENTICITY_AND_FETCH_TIME_UNATTESTED');return response
    # Even a structurally valid supplied payload never grants accounting authority.
    response['structurally_settlement_ready']=True
    return response


def audit_archived_ticket_only(ticket, archived_sources):
    """Definitively blocked absent original official result+dividend source payloads."""
    category={r.get('category') for r in archived_sources}
    return {'schema':'WIN_SETTLEMENT_ARCHIVE_EVIDENCE_V1','ticket_id':ticket.get('ticket_id'),
            'read_only':True,'eligible_for_bookkeeping':False,
            'primary_complete_result_archived':'OFFICIAL_COMPLETE_RESULTS' in category,
            'primary_dividend_archived':'OFFICIAL_RACEDAY_RESULTS' in category,
            'status':'BLOCKED_NO_PRIMARY_SETTLEMENT_PAYLOADS'}


def main():
    p=argparse.ArgumentParser();p.add_argument('--ticket-json',type=Path,required=True)
    p.add_argument('--complete-json',type=Path);p.add_argument('--raceday-json',type=Path)
    p.add_argument('--output',type=Path,required=True)
    a=p.parse_args();ticket=json.loads(a.ticket_json.read_text());complete=json.loads(a.complete_json.read_text()) if a.complete_json else None
    raceday=json.loads(a.raceday_json.read_text()) if a.raceday_json else None
    report=assess_winner_settlement(ticket=ticket,complete=complete,raceday=raceday)
    a.output.write_text(json.dumps(report,indent=2)+'\n');print(json.dumps(report,indent=2))

if __name__=='__main__':main()
