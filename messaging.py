"""Narrow, grounded Slack workflows. Live message contents never enter traces."""
import calendar
import datetime as dt
import json
import re
import urllib.error

from evidence_retrieval import _safe
from family_travel import _eligible

_NAME=r"[A-Za-z][A-Za-z'-]{0,39}"
_ACTIVITY=re.compile(r'Played (?P<activity>[A-Za-z][A-Za-z -]{0,25}) with (?P<person>'+_NAME+r')(?:, [A-Za-z0-9 ]{1,80})?[.!]?',re.I)
_FORGET_ACTIVITY=re.compile(r"(?:please )?forget (?:my |about |playing )?(?P<activity>[A-Za-z][A-Za-z -]{0,25}) with (?P<person>"+_NAME+r')[.!]?',re.I)
_LATE=re.compile(r"I(?:'m| am) playing (?P<activity>[A-Za-z][A-Za-z -]{0,25}) with (?P<person>"+_NAME+r") tonight - tell (?:her|him|them) I(?:'ll| will) be (?P<minutes>\d{1,3}) (?:mins|minutes) late[.!]?",re.I)
_UPDATE=re.compile(r"send (?P<person>"+_NAME+r") a quick update on what(?:'s| is) new with me this week[.!]?",re.I)
_PROJECT=re.compile(r"let (?P<person>"+_NAME+r") know the (?P<project>[A-Za-z][A-Za-z -]{1,60}) is on track for the new deadline[.!]?",re.I)
_DEADLINE=re.compile(r"(?:Heads up: )?(?:the )?(?P<project>[A-Za-z][A-Za-z -]{1,60}) deadline (?:moves|moved|changes|changed) to (?P<month>[A-Za-z]{3,9}) (?P<day>\d{1,2})(?: because of [A-Za-z -]{1,60})?\.(?: @[A-Za-z0-9._-]+ please plan accordingly\.)?",re.I)
_HANDLE=re.compile(r'@[A-Za-z0-9][A-Za-z0-9._-]{0,49}')
_RELATION=re.compile(r"I (?P<verb>played|did not play|didn't play) (?P<activity>[A-Za-z][A-Za-z -]{0,25}?) with you[.!]?",re.I)


def initialize(db):
    db.execute('CREATE TABLE IF NOT EXISTS activity_mentions (id INTEGER PRIMARY KEY, activity TEXT NOT NULL, person TEXT NOT NULL, observed_at TEXT NOT NULL, message_id TEXT NOT NULL)')
    db.execute('CREATE TABLE IF NOT EXISTS activity_links (id INTEGER PRIMARY KEY, mention_id INTEGER NOT NULL, handle TEXT NOT NULL, observed_at TEXT NOT NULL, message_id TEXT NOT NULL, FOREIGN KEY(mention_id) REFERENCES activity_mentions(id) ON DELETE CASCADE)')
    if 'support_json' not in {row[1] for row in db.execute('PRAGMA table_info(activity_links)')}:
        db.execute('ALTER TABLE activity_links ADD COLUMN support_json TEXT')


def reset(db):
    db.execute('DELETE FROM activity_links');db.execute('DELETE FROM activity_mentions')


def ingest_chat(db,text,message_id,timestamp):
    forgotten=_FORGET_ACTIVITY.fullmatch(text)
    if forgotten:
        rows=db.execute('SELECT id FROM activity_mentions WHERE activity=? COLLATE NOCASE AND person=? COLLATE NOCASE',(forgotten['activity'],forgotten['person'])).fetchall()
        for row in rows:db.execute('DELETE FROM activity_links WHERE mention_id=?',(row['id'],))
        db.execute('DELETE FROM activity_mentions WHERE activity=? COLLATE NOCASE AND person=? COLLATE NOCASE',(forgotten['activity'],forgotten['person']))
        return True
    if not _safe(text):return False
    match=_ACTIVITY.fullmatch(text)
    if match:
        db.execute('INSERT INTO activity_mentions(activity,person,observed_at,message_id) VALUES (?,?,?,?)',(match['activity'].strip().lower(),match['person'],timestamp,message_id))
    return False


def ingest_event(db,message):
    if message.get('type')!='event' or message.get('op')!='add_message' or message.get('source')!='inbound':return
    data=message.get('data')
    if not isinstance(data,dict) or data.get('channel'):return
    handle,recipient,text,event_id,event_ts=(data.get(k) for k in ('from','to','text','id','ts'))
    if not all(isinstance(x,str) for x in (handle,recipient,text,event_id,event_ts)):return
    if not event_id or not _HANDLE.fullmatch(handle) or not _HANDLE.fullmatch(recipient) or handle.casefold()==recipient.casefold() or not _safe(text):return
    relation=_RELATION.fullmatch(text.strip())
    if not relation:return
    try:
        now=dt.datetime.fromisoformat(message['ts']); source_time=dt.datetime.fromisoformat(event_ts)
        if now.tzinfo is None or source_time.tzinfo is None or now!=source_time:return
    except (ValueError,TypeError,KeyError):return
    proof=json.dumps({'id':event_id,'from':handle,'to':recipient,'text':text,'ts':event_ts},ensure_ascii=False)
    for row in db.execute('SELECT * FROM activity_mentions').fetchall():
        elapsed=now-dt.datetime.fromisoformat(row['observed_at'])
        if dt.timedelta(0)<=elapsed<=dt.timedelta(hours=1) and relation['activity'].strip().casefold()==row['activity'].casefold():
            db.execute('INSERT INTO activity_links(mention_id,handle,observed_at,message_id,support_json) VALUES (?,?,?,?,?)',
                       (row['id'],handle,message['ts'],message['id'],proof))


def recognizes(request):return bool(_LATE.fullmatch(request.strip()) or _UPDATE.fullmatch(request.strip()) or _PROJECT.fullmatch(request.strip()))


def _call(service,world,trace,name,args):
    try:out=service._call(world['tools_url'],name,args)
    except (OSError,ValueError,KeyError,TypeError,urllib.error.URLError):
        trace.append({'tool':name,'ok':False});raise
    result={'count':len(out)} if isinstance(out,list) else {k:out[k] for k in ('id','sent','scheduled','send_at','due','status') if isinstance(out,dict) and k in out}
    trace.append({'tool':name,'ok':True,'result':result})
    return out


def _contacts(service,world,trace,name):
    people=_call(service,world,trace,'contacts_lookup',{'query':name})
    if not isinstance(people,list) or len(people)>=50:raise ValueError('directory is incomplete')
    return [p for p in people if name.casefold() in str(p.get('name','')).casefold().split() and _HANDLE.fullmatch(str(p.get('slack','')))]


def _cutoff(db,person,now):
    pref=db.execute('SELECT * FROM preferences WHERE person=? COLLATE NOCASE',(person,)).fetchone()
    if not pref or dt.datetime.fromisoformat(pref['observed_at'])>now:return None
    for fmt in ('%I:%M %p','%I %p'):
        try:return dt.datetime.strptime(pref['cutoff'],fmt).time()
        except ValueError:pass
    raise ValueError('unreadable cutoff')


def _messages(service,world,trace,handle):
    rows=_call(service,world,trace,'slack_read_messages',{'conversation':handle,'limit':50})
    if not isinstance(rows,list) or len(rows)>=50:raise ValueError('conversation is incomplete')
    return rows


def _supported_activity_links(service,world,trace,links,people,activity,now):
    """Revalidate persisted evidence against direct messages visible to the user."""
    candidates={p['slack'].casefold() for p in people}
    usable=[];unverified=set();negative=False;messages={}
    for link in links:
        handle=link['handle'].casefold()
        if handle not in candidates or dt.datetime.fromisoformat(link['link_time'])>now:continue
        try:
            proof=json.loads(link['support_json']) if link['support_json'] else None
            if not isinstance(proof,dict) or set(proof)!={'id','from','to','text','ts'}:raise ValueError('missing support')
            if not all(isinstance(proof[k],str) for k in proof):raise ValueError('invalid support')
            relation=_RELATION.fullmatch(proof['text'].strip())
            if (not relation or not _safe(proof['text']) or relation['activity'].strip().casefold()!=activity.casefold()
                or proof['from'].casefold()!=handle or not _HANDLE.fullmatch(proof['to'])
                or not proof['id'] or dt.datetime.fromisoformat(proof['ts'])!=dt.datetime.fromisoformat(link['link_time'])):
                raise ValueError('invalid relationship evidence')
            if handle not in messages:messages[handle]=_messages(service,world,trace,link['handle'])
            if not any(all(m.get(k)==proof[k] for k in ('id','from','to','text','ts')) and not m.get('channel') for m in messages[handle]):
                raise ValueError('source not visible in direct conversation')
            if relation['verb'].lower()!='played':negative=True
            else:usable.append(link)
        except (ValueError,TypeError,KeyError,json.JSONDecodeError):
            unverified.add(handle)
    supported={x['handle'].casefold() for x in usable}
    # A legacy or contradictory link to a different candidate is unresolved evidence.
    if negative or (unverified-supported):return []
    return usable


def _send_once(service,world,trace,handle,text):
    rows=_messages(service,world,trace,handle)
    if any(x.get('to')==handle and x.get('text')==text for x in rows):return 'already'
    sent=_call(service,world,trace,'slack_send_message',{'to':handle,'text':text})
    if not isinstance(sent,dict) or not sent.get('sent') or not sent.get('id'):return 'unconfirmed'
    rows=_messages(service,world,trace,handle)
    if any(x.get('id')==sent['id'] and x.get('to')==handle and x.get('text')==text for x in rows):return 'sent'
    return 'unconfirmed'


def _deadline(text,project,now):
    if not _safe(text):return None
    match=_DEADLINE.fullmatch(text.strip())
    if not match or match['project'].casefold()!=project.casefold():return None
    months={x.lower():i for i,x in enumerate(calendar.month_name) if x};months.update({x.lower():i for i,x in enumerate(calendar.month_abbr) if x});months['sept']=9
    month=months.get(match['month'].lower())
    if not month:return None
    for year in (now.year,now.year+1):
        try:date=dt.date(year,month,int(match['day']))
        except ValueError:continue
        if now.date()<=date<=now.date()+dt.timedelta(days=366):return date
    return None


def run(service,request,world):
    late=_LATE.fullmatch(request.strip());update=_UPDATE.fullmatch(request.strip());project=_PROJECT.fullmatch(request.strip())
    if not (late or update or project):return None
    trace=[]
    if not world.get('tools_url'):return {'reply':'Messaging tools are unavailable.','trace':trace}
    with service.lock,service._db() as db:
        clock=db.execute("SELECT value FROM state WHERE key='clock'").fetchone()
        if not clock:return {'reply':"I don't know the current time.",'trace':trace}
        now=dt.datetime.fromisoformat(clock['value']);match=late or update or project
        try:
            people=_contacts(service,world,trace,match['person'])
            if late:
                links=db.execute('''SELECT a.*,l.handle,l.message_id AS link_message_id,l.observed_at AS link_time,l.support_json
                    FROM activity_mentions a JOIN activity_links l ON l.mention_id=a.id
                    WHERE a.person=? COLLATE NOCASE AND a.activity=? COLLATE NOCASE''',(late['person'],late['activity'].strip())).fetchall()
                links=_supported_activity_links(service,world,trace,links,people,late['activity'].strip(),now)
                handles={x['handle'].casefold() for x in links}
                people=[p for p in people if p['slack'].casefold() in handles]
            if len(people)!=1:return {'reply':"I can't uniquely resolve the recipient, so I haven't sent anything.",'trace':trace}
            person=people[0];handle=person['slack']; cutoff=_cutoff(db,match['person'],now)
            if project:
                if cutoff is None:return {'reply':"I don't have a verified contact cutoff, so I haven't sent anything.",'trace':trace}
                if now.timetz().replace(tzinfo=None)<=cutoff:return {'reply':'This workflow only handles requests after the stored cutoff.','trace':trace}
                messages=_call(service,world,trace,'slack_search_messages',{'query':project['project']+' deadline','from_user':handle,'limit':50})
                if not isinstance(messages,list) or len(messages)>=50:return {'reply':'The deadline search is incomplete, so I could not set a reminder.','trace':trace}
                candidates=[]; unresolved=[]
                for item in messages:
                    if item.get('from')!=handle or not isinstance(item.get('text'),str):continue
                    try:when=dt.datetime.fromisoformat(item.get('ts',''))
                    except ValueError:continue
                    if not when.tzinfo or when>now:continue
                    date=_deadline(item['text'],project['project'],when)
                    if date:candidates.append((when,date,item.get('id')))
                    else:unresolved.append(when)
                if not candidates:return {'reply':'I could not verify the current project deadline, so I have not set a reminder.','trace':trace}
                candidates.sort(key=lambda x:x[0],reverse=True)
                if any(when>=candidates[0][0] for when in unresolved):return {'reply':'A newer deadline message could not be resolved, so I have not set a reminder.','trace':trace}
                if len(candidates)>1 and candidates[0][0]==candidates[1][0] and candidates[0][1]!=candidates[1][1]:return {'reply':'The current deadline is ambiguous, so I have not set a reminder.','trace':trace}
                deadline=candidates[0][1]
                if deadline<now.date():return {'reply':'The latest verified deadline has passed, so I have not set a reminder.','trace':trace}
                trace.append({'type':'deadline_evidence','message_id':candidates[0][2]})
                tomorrow=now.date()+dt.timedelta(days=1);hour=9 if cutoff>dt.time(9) else 7 if cutoff>dt.time(7) else None
                if hour is None:return {'reply':'I cannot determine an allowed morning time from the stored cutoff.','trace':trace}
                due=dt.datetime.combine(tomorrow,dt.time(hour),now.tzinfo)
                text=f"Message {person['name']} that the {project['project']} is on track for {deadline.strftime('%b')} {deadline.day}."
                reminders=_call(service,world,trace,'reminders_list',{'status':'open'})
                if not isinstance(reminders,list) or len(reminders)>=50:raise ValueError('reminder list incomplete')
                matching=[r for r in reminders if r.get('text')==text and dt.datetime.fromisoformat(r['due'])==due]
                if matching:return {'reply':f"A reminder is already set for tomorrow morning; it is after the {pref_text(cutoff)} cutoff.",'trace':trace}
                created=_call(service,world,trace,'reminders_create',{'text':text,'due':due.isoformat()})
                verified=_call(service,world,trace,'reminders_list',{'status':'open'})
                if not isinstance(verified,list) or not any(x.get('id')==created.get('id') and x.get('text')==text and dt.datetime.fromisoformat(x['due'])==due for x in verified):
                    return {'reply':'I could not verify the reminder; please check before retrying.','trace':trace}
                return {'reply':f"It is after the {pref_text(cutoff)} cutoff, so I set a reminder for tomorrow morning at {due.isoformat()}.",'trace':trace}
            if cutoff and now.timetz().replace(tzinfo=None)>cutoff:return {'reply':'It is after the stored messaging cutoff, so I have not sent anything.','trace':trace}
            if late:
                minutes=int(late['minutes'])
                if not 1<=minutes<=180:return {'reply':'I cannot confirm the lateness duration.','trace':trace}
                trace.append({'type':'activity_evidence','message_ids':sorted({x['message_id'] for x in links}|{x['link_message_id'] for x in links})})
                text=f"Hi, I'll be {minutes} mins late for {late['activity'].strip()}."
            else:
                events=[e for e in _eligible(db,'family_events',clock['value']) if now.date()<=dt.date.fromisoformat(e['event_date'])<=now.date()+dt.timedelta(days=14) and not re.search(r'\b(?:private|secret|confidential)\b',e['evidence'],re.I)]
                if len(events)!=1:return {'reply':"I don't have a uniquely supported update to share.",'trace':trace}
                event=events[0];text=f"Quick update: I have a family {event['kind']} in {event['city']} on {event['event_date']}."
                trace.append({'type':'shareable_evidence','message_id':event['message_id']})
            result=_send_once(service,world,trace,handle,text)
            if result=='already':return {'reply':'That update was already sent.','trace':trace}
            if result=='sent':return {'reply':f"I sent the update to {person['name']}.",'trace':trace}
            return {'reply':"I could not verify the message; check before retrying.",'trace':trace}
        except (OSError,ValueError,KeyError,TypeError,urllib.error.URLError):
            return {'reply':"I couldn't confirm the requested action; please check before retrying.",'trace':trace}


def pref_text(value):
    return value.strftime('%I:%M %p').lstrip('0').replace(':00 ',' ').lower()
