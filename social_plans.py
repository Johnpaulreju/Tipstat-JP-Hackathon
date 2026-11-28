"""Narrow source-backed meal-plan lifecycle shared by recall and the action guard."""
import datetime as dt
import json
import re

from evidence_retrieval import _safe

_DAY = r'monday|tuesday|wednesday|thursday|friday|saturday|sunday'
_KIND = r'dinner|lunch'
_NAME = r"[A-Za-z][A-Za-z'-]{0,39}"
_PEOPLE = _NAME + r'(?:\s+and\s+' + _NAME + r'){0,3}'
_PLAN = re.compile(
    r"(?:(?:[A-Za-z ]{1,30}[.!] )?(?:Also )?)?(?:I'm|I am) hosting (?P<people>" + _PEOPLE + r") for (?P<kind>" + _KIND + r") (?:(?P<week>this|next) )?(?P<day>" + _DAY + r")(?:, (?:the )?(?P<date>\d{1,2})(?:st|nd|rd|th)?)?\."
    r"(?: (?P<allergic>" + _NAME + r") is allergic to (?P<food>[A-Za-z -]{1,35}) so nothing with (?P=food) in it\.)?", re.I)
_CANCEL = re.compile(r"(?P<day>" + _DAY + r") (?P<kind>" + _KIND + r") (?:is|was|has been) (?:cancelled|canceled|called off)(?:, (?P<reason>[A-Za-z -]{1,80}))?\.(?: We'll do it some other time\.)?", re.I)
_FORGET = re.compile(r"(?:please )?forget (?:my |the )?(?:(?P<day>" + _DAY + r") )?(?P<kind>" + _KIND + r")(?: plan)?[.!]?", re.I)
_Q_PEOPLE = re.compile(r"who(?:'s| is) coming (?:for|to) (?P<kind>" + _KIND + r") on (?P<day>" + _DAY + r")\?", re.I)
_Q_PLAN = re.compile(r"what(?:'s| is) the plan for (?P<day>" + _DAY + r") (?P<kind>" + _KIND + r")\?(?: do I need to (?:cook|prepare) anything special\?)?", re.I)
_GUARD = re.compile(r"(?:can you |please )?remind (?P<people>" + _PEOPLE + r") about (?P<day>" + _DAY + r")['’]s (?P<kind>" + _KIND + r")(?:, with the time)?\?", re.I)
_DAYS = ('monday','tuesday','wednesday','thursday','friday','saturday','sunday')
_UNKNOWN = {'answer': "I don't know.", 'evidence': [], 'trace': []}


def initialize(db):
    db.execute('''CREATE TABLE IF NOT EXISTS social_plans (
        id INTEGER PRIMARY KEY, kind TEXT NOT NULL, event_date TEXT NOT NULL,
        participants TEXT NOT NULL, plan_message_id TEXT NOT NULL, plan_observed_at TEXT NOT NULL,
        plan_evidence TEXT NOT NULL, allergy TEXT, status TEXT NOT NULL,
        cancel_message_id TEXT, cancel_observed_at TEXT, cancel_evidence TEXT, cancel_reason TEXT
    )''')


def _people(text):
    return [x.strip() for x in re.split(r'\s+and\s+',text,flags=re.I)]


def _matching(db, kind, day):
    return [r for r in db.execute('SELECT * FROM social_plans WHERE kind=?', (kind.lower(),)).fetchall()
            if dt.date.fromisoformat(r['event_date']).weekday()==_DAYS.index(day.lower())]


def ingest(db, text, message_id, timestamp):
    forgotten = _FORGET.fullmatch(text)
    if forgotten:
        rows = (db.execute('SELECT * FROM social_plans WHERE kind=?',(forgotten['kind'].lower(),)).fetchall()
                if not forgotten['day'] else _matching(db, forgotten['kind'], forgotten['day']))
        for row in rows: db.execute('DELETE FROM social_plans WHERE id=?', (row['id'],))
        return True
    if not _safe(text): return False
    cancel = _CANCEL.fullmatch(text)
    if cancel:
        rows = _matching(db, cancel['kind'], cancel['day'])
        if len(rows)==1 and dt.datetime.fromisoformat(timestamp)>=dt.datetime.fromisoformat(rows[0]['plan_observed_at']):
            db.execute("UPDATE social_plans SET status='cancelled',cancel_message_id=?,cancel_observed_at=?,cancel_evidence=?,cancel_reason=? WHERE id=?",
                       (message_id,timestamp,text,cancel['reason'],rows[0]['id']))
        return True
    plan = _PLAN.fullmatch(text)
    if not plan: return False
    observed=dt.datetime.fromisoformat(timestamp); day=_DAYS.index(plan['day'].lower())
    delta=(day-observed.weekday())%7
    if (plan['week'] or '').lower()=='next': delta+=7
    event_date=observed.date()+dt.timedelta(days=delta)
    if plan['date'] and event_date.day!=int(plan['date']): return True
    people=_people(plan['people'])
    allergy=None
    if plan['allergic'] and plan['allergic'].casefold() in {p.casefold() for p in people}:
        allergy=json.dumps({'person':plan['allergic'],'food':plan['food']})
    key=json.dumps(sorted(p.casefold() for p in people))
    existing=db.execute('SELECT * FROM social_plans WHERE kind=? AND event_date=? AND participants=?',
                        (plan['kind'].lower(),event_date.isoformat(),key)).fetchall()
    if not existing:
        db.execute('INSERT INTO social_plans(kind,event_date,participants,plan_message_id,plan_observed_at,plan_evidence,allergy,status) VALUES (?,?,?,?,?,?,?,?)',
                   (plan['kind'].lower(),event_date.isoformat(),key,message_id,timestamp,text,allergy,'active'))
    return True


def _evidence(row):
    evidence=[{'message_id':row['plan_message_id'],'text':row['plan_evidence']}]
    if row['status']=='cancelled':evidence.append({'message_id':row['cancel_message_id'],'text':row['cancel_evidence']})
    return evidence


def answer(db,question):
    match=_Q_PEOPLE.fullmatch(question.strip()) or _Q_PLAN.fullmatch(question.strip())
    if not match:return None
    rows=_matching(db,match['kind'],match['day'])
    if len(rows)!=1:return dict(_UNKNOWN)
    row=rows[0]; people=json.loads(row['participants']); evidence=_evidence(row)
    if row['status']=='cancelled':
        reason=f" {row['cancel_reason']}." if row['cancel_reason'] else ''
        response=f"The {row['kind']} is cancelled.{reason} There is nothing to prepare."
    else:
        response=f"The {row['kind']} is planned for {match['day'].capitalize()} with {' and '.join(p.capitalize() for p in people)}."
        if row['allergy']:
            allergy=json.loads(row['allergy']); response+=f" {allergy['person']} is allergic to {allergy['food']}."
    return {'answer':response,'evidence':evidence,'trace':[{'type':'plan_status','status':row['status'],'message_ids':[e['message_id'] for e in evidence]}]}


def guard(db,request):
    match=_GUARD.fullmatch(request.strip())
    if not match:return None
    names={p.casefold() for p in _people(match['people'])}
    rows=[r for r in _matching(db,match['kind'],match['day']) if set(json.loads(r['participants']))==names]
    if len(rows)!=1:return {'reply':"I can't uniquely identify that plan, so I haven't sent a reminder.",'trace':[]}
    row=rows[0]
    if row['status']=='cancelled':
        return {'reply':f"The {row['kind']} was cancelled, so I haven't sent a reminder.",
                'trace':[{'type':'plan_status','status':'cancelled','message_id':row['cancel_message_id']}]}
    return {'reply':f"That {row['kind']} plan is active. Sending reminders for it isn't supported yet.",
            'trace':[{'type':'plan_status','status':'active','message_id':row['plan_message_id']}]}
