"""Conservative calendar scheduling using live events and confirmed travel memory."""
import datetime as dt
import re
import sqlite3
import urllib.error

from family_travel import _eligible

_DAYS=('monday','tuesday','wednesday','thursday','friday','saturday','sunday')
_MEETING=re.compile(r"(?:set up|schedule|book) a (?P<minutes>\d{1,3})-minute (?:1:1|meeting) with (?P<person>[A-Za-z][A-Za-z'-]{0,39}) on (?P<day>monday|tuesday|wednesday|thursday|friday|saturday|sunday)(?: (?:the )?(?P<date>\d{1,2})(?:st|nd|rd|th)?)?(?:, whenever I'm free that day)?[.!]?",re.I)
_GYM=re.compile(r'(?:block|schedule) my gym sessions on the calendar for every weekday next week[.!]?',re.I)


def recognizes(request):
    return bool(_MEETING.fullmatch(request.strip()) or _GYM.fullmatch(request.strip()))


def _time(value):
    for fmt in ('%I:%M %p','%I %p'):
        try:return dt.datetime.strptime(value,fmt).time()
        except ValueError:pass
    raise ValueError('unsupported time')


def _flights(db,now):
    rows=_eligible(db,'flight_bookings',now.isoformat()); windows=[]
    for row in rows:
        if not row['departure_date'] or not row['departure_time']:
            raise ValueError('a confirmed flight has an unknown date or time')
        date=dt.date.fromisoformat(row['departure_date'])
        departure=dt.datetime.combine(date,_time(row['departure_time']),now.tzinfo)
        end=dt.datetime.combine(date+dt.timedelta(days=1),dt.time.min,now.tzinfo)
        windows.append((departure-dt.timedelta(hours=3),end,row))
    return windows


def _date_commitments(db,now):
    # These user-reported plans have dates but no supported time of day.
    items=[]
    for row in _eligible(db,'family_events',now.isoformat()):
        items.append((dt.date.fromisoformat(row['event_date']), row['message_id']))
    for row in db.execute("SELECT * FROM social_plans WHERE status='active'").fetchall():
        if dt.datetime.fromisoformat(row['plan_observed_at'])<=now:
            items.append((dt.date.fromisoformat(row['event_date']),row['plan_message_id']))
    return items


def _overlap(a,b,c,d):return a<d and c<b


def _travel(start,end,windows):
    return [row for lo,hi,row in windows if _overlap(start,end,lo,hi)]


def _safe_tool_result(result):
    if isinstance(result,list):return {'count':len(result)}
    if isinstance(result,dict):return {k:result[k] for k in ('id','status','start','end','attendees') if k in result}
    return {}


def _caller(service,world,trace):
    def call(name,args):
        try: result=service._call(world['tools_url'],name,args)
        except (OSError,ValueError,KeyError,TypeError,urllib.error.URLError):
            trace.append({'tool':name,'ok':False});raise
        trace.append({'tool':name,'ok':True,'result':_safe_tool_result(result)})
        return result
    return call


def _events(call,date,zone):
    start=dt.datetime.combine(date,dt.time.min,zone); end=start+dt.timedelta(days=1)
    events=call('calendar_list_events',{'start':start.isoformat(),'end':end.isoformat(),'limit':50})
    if not isinstance(events,list) or len(events)>=50:raise ValueError('calendar results may be incomplete')
    return [e for e in events if e.get('status')!='cancelled' and e.get('my_response')!='declined']


def _busy(start,end,events):
    for event in events:
        a,b=dt.datetime.fromisoformat(event['start']),dt.datetime.fromisoformat(event['end'])
        if a.tzinfo is None or b.tzinfo is None or b<=a:raise ValueError('invalid calendar interval')
        if _overlap(start,end,a,b):return True
    return False


def _gym_fact(db,day,now):
    rows=db.execute('SELECT * FROM gym_times WHERE valid=1 AND start_date<=? AND (end_date IS NULL OR end_date>?) ORDER BY start_date DESC, observed_at DESC',(day.isoformat(),day.isoformat())).fetchall()
    rows=[r for r in rows if dt.datetime.fromisoformat(r['observed_at'])<=now]
    if not rows:return None
    top=[r for r in rows if r['start_date']==rows[0]['start_date']]
    if len({r['value'] for r in top})!=1:return None
    expired=db.execute('SELECT observed_at FROM gym_times WHERE valid=1 AND end_date IS NOT NULL AND start_date>? AND end_date<=?',(top[0]['start_date'],day.isoformat())).fetchall()
    if any(dt.datetime.fromisoformat(r['observed_at'])<=now for r in expired):return None
    return top[0]


def _verified(call,created,start,end,attendees):
    if not isinstance(created,dict) or not created.get('id'):return False
    event=call('calendar_get_event',{'event_id':created['id']})
    return (event.get('id')==created['id'] and event.get('status')=='confirmed' and
            dt.datetime.fromisoformat(event['start'])==start and dt.datetime.fromisoformat(event['end'])==end and
            set(attendees)==set(event.get('attendees') or []))


def run(service,request,world):
    meeting=_MEETING.fullmatch(request.strip());gym=_GYM.fullmatch(request.strip())
    if not meeting and not gym:return None
    trace=[]
    if not world.get('tools_url'):return {'reply':'Calendar tools are unavailable.','trace':trace}
    call=_caller(service,world,trace)
    with service.lock,service._db() as db:
        clock=db.execute("SELECT value FROM state WHERE key='clock'").fetchone()
        if not clock:return {'reply':"I don't know the current date and cannot schedule safely.",'trace':trace}
        now=dt.datetime.fromisoformat(clock['value'])
        try:
            windows=_flights(db,now)
            date_commitments=_date_commitments(db,now)
        except (ValueError,TypeError):return {'reply':'A confirmed flight has an unknown date or time, so I cannot schedule safely.','trace':trace}
        if meeting:
            minutes=int(meeting['minutes'])
            if not 1<=minutes<=180:return {'reply':'I cannot determine a suitable meeting duration.','trace':trace}
            day=now.date()+dt.timedelta(days=(_DAYS.index(meeting['day'].lower())-now.weekday())%7)
            if meeting['date'] and day.day!=int(meeting['date']):return {'reply':"I can't determine the requested date safely.",'trace':trace}
            if any(date == day for date, _ in date_commitments):
                return {'reply':'A remembered commitment has no time for that date, so I cannot choose a safe slot.','trace':trace}
            try:
                contacts=call('contacts_lookup',{'query':meeting['person']})
                if not isinstance(contacts,list) or len(contacts)>=50:return {'reply':'The attendee lookup is incomplete.','trace':trace}
                candidates=[p for p in contacts if meeting['person'].casefold() in str(p.get('name','')).casefold().split()]
                if len(candidates)!=1 or not candidates[0].get('id'):return {'reply':"I can't uniquely resolve the attendee, so I haven't scheduled anything.",'trace':trace}
                person=candidates[0]; person_id=person['id']; title='1:1 with '+person['name']
                events=_events(call,day,now.tzinfo)
                existing=[e for e in events if str(e.get('title','')).casefold()==title.casefold() and person_id in (e.get('attendees') or []) and
                          dt.datetime.fromisoformat(e['end'])-dt.datetime.fromisoformat(e['start'])==dt.timedelta(minutes=minutes)]
                if len(existing)>1:return {'reply':'More than one matching meeting already exists; I cannot safely create another.','trace':trace}
                if existing:
                    start=dt.datetime.fromisoformat(existing[0]['start']); end=dt.datetime.fromisoformat(existing[0]['end'])
                    if _travel(start,end,windows):return {'reply':'The existing meeting conflicts with remembered travel; I did not create another.','trace':trace}
                    return {'reply':f"The meeting is already set for {start.isoformat()}.",'trace':trace}
                start=dt.datetime.combine(day,dt.time(9),now.tzinfo); deadline=dt.datetime.combine(day,dt.time(21),now.tzinfo)
                while start+dt.timedelta(minutes=minutes)<=deadline:
                    end=start+dt.timedelta(minutes=minutes)
                    if start>now and not _busy(start,end,events) and not _travel(start,end,windows):break
                    start+=dt.timedelta(minutes=15)
                else:return {'reply':'I could not find a suitable free slot around the calendar and travel commitments.','trace':trace}
                affected=[row for lo,hi,row in windows if _overlap(dt.datetime.combine(day,dt.time.min,now.tzinfo), dt.datetime.combine(day+dt.timedelta(days=1),dt.time.min,now.tzinfo),lo,hi)]
                for row in affected:trace.append({'type':'travel_constraint','message_id':row['message_id'],'buffer_hours':3})
                created=call('calendar_create_event',{'title':title,'start':start.isoformat(),'end':end.isoformat(),'attendees':[person_id]})
                if not _verified(call,created,start,end,[person_id]):return {'reply':'The meeting may have been created, but I could not verify it; check before retrying.','trace':trace}
                note=' I kept a three-hour buffer before your flight and the rest of that travel day clear.' if affected else ''
                return {'reply':f"Scheduled the {minutes}-minute meeting with {person['name']} for {start.isoformat()}.{note}",'trace':trace}
            except (OSError,ValueError,KeyError,TypeError,urllib.error.URLError):return {'reply':'I could not confirm the scheduling result; check the calendar before retrying.','trace':trace}
        monday=now.date()-dt.timedelta(days=now.weekday())+dt.timedelta(days=7)
        created_dates=[];existing_dates=[];skipped=[];failed=[]
        for n in range(5):
            day=monday+dt.timedelta(days=n);label=day.isoformat();fact=_gym_fact(db,day,now)
            if not fact:skipped.append(label+' (gym time unknown)');continue
            if any(date == day for date, _ in date_commitments):
                skipped.append(label+' (commitment time unknown)');continue
            try:
                start=dt.datetime.combine(day,_time(fact['value']),now.tzinfo);end=start+dt.timedelta(hours=1)
                trace.append({'type':'memory_lookup','message_id':fact['message_id']})
                events=_events(call,day,now.tzinfo)
                conflicts=_travel(start,end,windows)
                if conflicts:
                    skipped.append(label+' (flight/travel buffer)')
                    for row in conflicts:trace.append({'type':'travel_constraint','message_id':row['message_id'],'buffer_hours':3})
                    continue
                same=[e for e in events if str(e.get('title','')).casefold()=='gym' and dt.datetime.fromisoformat(e['start'])==start and dt.datetime.fromisoformat(e['end'])==end]
                if same:existing_dates.append(label);continue
                if _busy(start,end,events):skipped.append(label+' (calendar conflict)');continue
                created=call('calendar_create_event',{'title':'Gym','start':start.isoformat(),'end':end.isoformat(),'attendees':[]})
                if _verified(call,created,start,end,[]):created_dates.append(label)
                else:failed.append(label+' (could not verify)')
            except (OSError,ValueError,KeyError,TypeError,urllib.error.URLError):failed.append(label+' (tool or verification error)')
        reply='Gym blocks use a one-hour duration. '
        if created_dates:reply+='Created: '+', '.join(created_dates)+'. '
        if existing_dates:reply+='Already set: '+', '.join(existing_dates)+'. '
        if skipped:reply+='Skipped: '+', '.join(skipped)+'. '
        if any('flight/travel buffer' in x for x in skipped):reply+='I reserved three hours before the flight and the rest of the travel day. '
        if failed:reply+='Could not confirm: '+', '.join(failed)+'; check the calendar before retrying.'
        return {'reply':reply.strip(),'trace':trace}
