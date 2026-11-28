"""Narrow, evidence-linked family events, confirmed flights and pending gifts."""
import calendar
import datetime as dt
import json
import re

from evidence_retrieval import _safe

_NAME = r"[A-Za-z][A-Za-z'-]{0,39}"
_KIND = r'engagement|wedding|birthday|anniversary'
_WEEKDAY = r'monday|tuesday|wednesday|thursday|friday|saturday|sunday'
_MONTH = r'january|february|march|april|may|june|july|august|september|october|november|december|jan|feb|mar|apr|jun|jul|aug|sep|sept|oct|nov|dec'
_EVENT = re.compile(r'(?:(?P<caller>' + _NAME + r') just called\.\s*)?My (?:cousin|sibling|friend|sister|brother|aunt|uncle) (?P<person>' + _NAME + r")[’']s (?P<kind>" + _KIND + r') is on (?P<weekday>' + _WEEKDAY + r'),? (?P<day>\d{1,2})(?:st|nd|rd|th)? (?P<month>' + _MONTH + r') in (?P<city>' + _NAME + r')\.', re.I)
_FLIGHT = re.compile(r'^Booked my flight (?:for|to) (?P<city>' + _NAME + r')\.\s*(?P<carrier>[A-Za-z][A-Za-z ]{0,30}?)\s+(?P<code>[A-Za-z0-9]{2,3}\s*\d{1,4}),\s*(?P<weekday>' + _WEEKDAY + r') (?P<day>\d{1,2})(?:st|nd|rd|th)?\s+(?P<month>' + _MONTH + r'),\s*(?P<time>\d{1,2}(?::\d{2})?\s*(?:am|pm))(?: from (?P<origin>[A-Za-z]{2,30}))?\.$',re.I)
_FLIGHT_DEST_ONLY = re.compile(r'^Booked my flight (?:for|to) (?P<city>' + _NAME + r')\.$',re.I)
_TASK = re.compile(r"(?:(?:yep|yes|ok|okay|right)[.!]\s*)?(?:still\s+)?need to (?:get|buy)\s+(?P<person>" + _NAME + r")[’']s gift\.\s*(?:Thinking|I(?:'m| am) thinking)(?: maybe| of)?\s+(?P<idea>(?:(?:a|an)\s+)?[A-Za-z][A-Za-z -]{0,60})[.!]?",re.I)
_FORGET_GIFT = re.compile(r"(?:please\s+)?(?:actually\s+)?forget (?:what I (?:said|told you) about |about |the |my )?(?:(?P<person>" + _NAME + r")[’']s )?gift(?: idea| details)?[.!]?",re.I)
_TASK_DONE = re.compile(r"I (?:bought|got|purchased) (?P<person>" + _NAME + r")[’']s gift[.!]?",re.I)
_FORGET_FLIGHT = re.compile(r'(?:please )?forget (?:my |the |what I told you about my )?(?:confirmed |booked )?flight(?: (?:to|for) (?P<city>' + _NAME + r'))?(?: details)?[.!]?',re.I)
_DAYS = re.compile(r'how many days (?:until|left until|are there until) (?P<person>' + _NAME + r")[’']s (?P<kind>" + _KIND + r')\?',re.I)
_FLIGHT_Q = re.compile(r'(?:what|which) flight (?:am I taking|did I book|is booked) for the family (?:function|event) (?P<caller>' + _NAME + r') called about\?',re.I)
_EVENT_FORGET = re.compile(r"(?:please )?forget (?:my |the )?(?P<person>" + _NAME + r")[’']s (?P<kind>" + _KIND + r")[.!]?",re.I)
_WEEKLY_Q = re.compile(r"(?:anything|what(?: is|'s)) important (?:I should keep in mind|should I remember|is coming up) (?:for |during )?this week\?",re.I)
_IMPORTANCE = re.compile(r"\s*(This (?:one|event|occasion) is (?:(?:really|very|particularly|especially|quite) )*important[^.!?]*[.!?])",re.I)
_TASK_Q = re.compile(r'(?:anything left to sort out for the|what remains to do for (?:my|the)|what is left to do for (?:my|the)) (?P<city>' + _NAME + r') trip\?',re.I)
_WEEKDAYS = ('monday','tuesday','wednesday','thursday','friday','saturday','sunday')
_UNKNOWN = {'answer':"I don't know.",'evidence':[],'trace':[]}


def initialize(db):
    db.execute('CREATE TABLE IF NOT EXISTS family_events (id INTEGER PRIMARY KEY, person TEXT NOT NULL, kind TEXT NOT NULL, city TEXT NOT NULL, event_date TEXT NOT NULL, caller TEXT, observed_at TEXT NOT NULL, message_id TEXT NOT NULL, evidence TEXT NOT NULL)')
    db.execute('CREATE TABLE IF NOT EXISTS flight_bookings (id INTEGER PRIMARY KEY, city TEXT NOT NULL, flight TEXT, carrier TEXT, departure_date TEXT, departure_time TEXT, origin TEXT, observed_at TEXT NOT NULL, message_id TEXT NOT NULL, evidence TEXT NOT NULL)')
    db.execute('CREATE TABLE IF NOT EXISTS pending_gifts (id INTEGER PRIMARY KEY, person TEXT NOT NULL, idea TEXT NOT NULL, observed_at TEXT NOT NULL, message_id TEXT NOT NULL, evidence TEXT NOT NULL)')


def reset(db):
    for table in ('family_events','flight_bookings','pending_gifts'):
        db.execute('DELETE FROM ' + table)


def _date(weekday, day, month, observed):
    names={name.lower():i for i,name in enumerate(calendar.month_name) if name}
    names.update({name.lower():i for i,name in enumerate(calendar.month_abbr) if name})
    names['sept']=9
    month_number=names[month.lower()]; ref=dt.datetime.fromisoformat(observed).date()
    # Year is not explicitly given: accept only the next matching occurrence within a year.
    for year in (ref.year,ref.year+1):
        try: value=dt.date(year,month_number,int(day))
        except ValueError:continue
        if ref<=value<=ref+dt.timedelta(days=366) and value.weekday()==_WEEKDAYS.index(weekday.lower()):return value.isoformat()
    return None


def _time(value):
    m=re.fullmatch(r'(\d{1,2})(?::(\d{2}))?\s*(am|pm)',value,re.I)
    if not m or not 1<=int(m[1])<=12 or int(m[2] or 0)>59:return None
    return f'{int(m[1])}:{m[2]} {m[3].lower()}' if m[2] else f'{int(m[1])} {m[3].lower()}'


def ingest(db,text,message_id,timestamp):
    forgotten_event=_EVENT_FORGET.fullmatch(text)
    if forgotten_event:
        db.execute('DELETE FROM family_events WHERE person=? COLLATE NOCASE AND kind=? COLLATE NOCASE',(forgotten_event['person'],forgotten_event['kind']))
        return True
    forgotten_gift = _FORGET_GIFT.fullmatch(text)
    if forgotten_gift:
        if forgotten_gift['person']:
            db.execute('DELETE FROM pending_gifts WHERE person=? COLLATE NOCASE', (forgotten_gift['person'],))
        else:
            db.execute('DELETE FROM pending_gifts')
        return False  # The existing gift-memory handler must erase its copy too.
    forget=_FORGET_FLIGHT.fullmatch(text)
    if forget:
        if forget['city']: db.execute('DELETE FROM flight_bookings WHERE city=? COLLATE NOCASE',(forget['city'],))
        else: db.execute('DELETE FROM flight_bookings')
        return True
    if not _safe(text):return False
    done=_TASK_DONE.fullmatch(text)
    if done:
        db.execute('DELETE FROM pending_gifts WHERE person=? COLLATE NOCASE', (done['person'],))
        return False
    event=_EVENT.match(text)
    if event:
        date=_date(event['weekday'],event['day'],event['month'],timestamp)
        if date:
            db.execute('INSERT INTO family_events(person,kind,city,event_date,caller,observed_at,message_id,evidence) VALUES (?,?,?,?,?,?,?,?)',
                       (event['person'],event['kind'].lower(),event['city'],date,event['caller'],timestamp,message_id,event.group(0) + ((' ' + important.group(1)) if (important := _IMPORTANCE.match(text,event.end())) else '')))
    flight=_FLIGHT.fullmatch(text)
    if flight:
        date=_date(flight['weekday'],flight['day'],flight['month'],timestamp); departure=_time(flight['time'])
        if date and departure:
            code=re.sub(r'\s+','',flight['code']).upper(); code=re.sub(r'(?<=\D)(?=\d{3,4}$)',' ',code)
            db.execute('INSERT INTO flight_bookings(city,flight,carrier,departure_date,departure_time,origin,observed_at,message_id,evidence) VALUES (?,?,?,?,?,?,?,?,?)',
                       (flight['city'],code,flight['carrier'],date,departure,flight['origin'],timestamp,message_id,text))
    incomplete = _FLIGHT_DEST_ONLY.fullmatch(text)
    if incomplete:
        db.execute('INSERT INTO flight_bookings(city,flight,carrier,departure_date,departure_time,origin,observed_at,message_id,evidence) VALUES (?,?,?,?,?,?,?,?,?)',
                   (incomplete['city'],None,None,None,None,None,timestamp,message_id,text))
    task=_TASK.fullmatch(text)
    if task:
        db.execute('DELETE FROM pending_gifts WHERE person=? COLLATE NOCASE',(task['person'],))
        db.execute('INSERT INTO pending_gifts(person,idea,observed_at,message_id,evidence) VALUES (?,?,?,?,?)',
                   (task['person'],task['idea'].strip(),timestamp,message_id,text))
    # Let the existing gift path also process the same user statement.
    return False


def _eligible(db,table,clock):
    now=dt.datetime.fromisoformat(clock)
    return [r for r in db.execute('SELECT * FROM '+table+' ORDER BY id').fetchall() if dt.datetime.fromisoformat(r['observed_at'])<=now]


def _result(text, rows):
    evidence=[]; seen={}
    for row in rows:
        mid = row['message_id']
        if mid not in seen:
            item={'message_id':mid,'text':row['evidence']}; evidence.append(item); seen[mid]=item
        elif row['evidence'] not in seen[mid]['text']:
            seen[mid]['text'] += '\n' + row['evidence']
    return {'answer':text,'evidence':evidence,'trace':[{'type':'linked_recall','message_ids':[e['message_id'] for e in evidence]}]}


def _bookings(bookings,event):
    date=dt.date.fromisoformat(event['event_date'])
    return [b for b in bookings if b['city'].casefold()==event['city'].casefold()
            and (not b['departure_date'] or 0<=(date-dt.date.fromisoformat(b['departure_date'])).days<=7)]


def answer(db,question):
    days=_DAYS.fullmatch(question.strip()); flight=_FLIGHT_Q.fullmatch(question.strip()); task=_TASK_Q.fullmatch(question.strip()); weekly=_WEEKLY_Q.fullmatch(question.strip())
    if not (days or flight or task or weekly):return None
    clock=db.execute("SELECT value FROM state WHERE key='clock'").fetchone()
    if not clock:return dict(_UNKNOWN)
    events=_eligible(db,'family_events',clock['value'])
    if weekly:
        today=dt.datetime.fromisoformat(clock['value']).date()
        selected=[e for e in events if 0 <= (dt.date.fromisoformat(e['event_date'])-today).days <= 7 and _IMPORTANCE.search(e['evidence'])]
        if len(selected)!=1:return dict(_UNKNOWN)
        event=selected[0]; rows=[event]
        response=f"Important: {event['person']}'s {event['kind']} is on {event['event_date']} in {event['city']}."
        tasks=[t for t in _eligible(db,'pending_gifts',clock['value']) if t['person'].casefold()==event['person'].casefold()]
        if len(tasks)==1:
            response+=f" You still need to buy {event['person']}'s gift; you considered {tasks[0]['idea']}.";rows.append(tasks[0])
        bookings=_bookings(_eligible(db,'flight_bookings',clock['value']),event)
        if len(bookings)==1 and all(bookings[0][k] for k in ('flight','departure_date','departure_time')):
            b=bookings[0];response+=f" The flight {b['flight']} is booked for {b['departure_date']} at {b['departure_time']}.";rows.append(b)
        return _result(response,rows)
    if days:
        selected=[e for e in events if e['person'].casefold()==days['person'].casefold() and e['kind']==days['kind'].lower()]
        if len(selected)!=1:return dict(_UNKNOWN)
        event=selected[0]; n=(dt.date.fromisoformat(event['event_date'])-dt.datetime.fromisoformat(clock['value']).date()).days
        if n<0:return dict(_UNKNOWN)
        return _result(f"{n} days until {event['person']}'s {event['kind']} on {event['event_date']}.",[event])
    if flight:
        selected=[e for e in events if e['caller'] and e['caller'].casefold()==flight['caller'].casefold()]
        if len(selected)!=1:return dict(_UNKNOWN)
        event=selected[0]; bookings=_bookings(_eligible(db,'flight_bookings',clock['value']),event)
        if len(bookings)!=1:return dict(_UNKNOWN)
        b=bookings[0]
        if not all(b[k] for k in ('flight','carrier','departure_date','departure_time')):return dict(_UNKNOWN)
        origin=f" from {b['origin']}" if b['origin'] else ''
        return _result(f"Your confirmed {b['carrier']} flight {b['flight']}{origin} leaves on {b['departure_date']} at {b['departure_time']} for {event['city']}.",[event,b])
    selected=[e for e in events if e['city'].casefold()==task['city'].casefold()]
    if len(selected)!=1:return dict(_UNKNOWN)
    event=selected[0]
    tasks=[t for t in _eligible(db,'pending_gifts',clock['value']) if t['person'].casefold()==event['person'].casefold()]
    bookings=_bookings(_eligible(db,'flight_bookings',clock['value']),event)
    if len(tasks)!=1 or len(bookings)>1:return dict(_UNKNOWN)
    if bookings and not all(bookings[0][k] for k in ('flight','carrier','departure_date','departure_time')):return dict(_UNKNOWN)
    t=tasks[0]; text=f"You still need to buy {t['person']}'s gift; you were considering {t['idea']}."; rows=[event,t]
    if bookings:
        b=bookings[0];text+=f" The {b['carrier']} flight {b['flight']} is already booked for {b['departure_date']} at {b['departure_time']}.";rows.append(b)
    return _result(text,rows)
