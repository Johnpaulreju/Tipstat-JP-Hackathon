"""A narrow, deterministic gift-reminder memory path for the starter API.

No model calls are made. Only explicitly supported user statements are stored.
"""
from __future__ import annotations

import datetime as dt
import os
import re
import sqlite3
import threading
import urllib.error
import urllib.request
import json

import evidence_retrieval
import social_plans
import family_travel
import scheduling
import messaging

# Accept a bounded, direct statement, not instructions embedded in app content.
_GIFT = re.compile(
    r"(?:(?:yep|yes|ok|okay|right)[.!]\s*)?(?:still\s+)?need to (?:get|buy)\s+(?P<person>[A-Za-z][A-Za-z'-]{0,39})['’]s gift\.\s*"
    r"(?:Thinking|I(?:'m| am) thinking)(?: maybe| of)?\s+(?P<idea>(?:(?:a|an)\s+)?[A-Za-z][A-Za-z -]{0,60})[.!]?",
    re.IGNORECASE,
)
_FORGET = re.compile(r"(?:please\s+)?(?:actually\s+)?forget (?:what I (?:said|told you) about |about |the |my )?(?:(?P<person>[A-Za-z][A-Za-z'-]{0,39})['’]s )?gift(?: idea| details)?[.!]?", re.IGNORECASE)
_QUESTION = re.compile(r"(?:what(?:'s| is| was) (?:the |my )?(?:idea for |gift idea for )?|what (?:was|is) I (?:thinking of |planning on )?(?:getting|buying) )(?P<person>[A-Za-z][A-Za-z'-]{0,39})(?:['’]s gift| for (?:their|the) gift| for a gift)?\??", re.IGNORECASE)
_REQUEST = re.compile(r"(?:please\s+)?remind me (?:on )?(?P<day>monday|tuesday|wednesday|thursday|friday|saturday|sunday)(?: (?:the )?(?P<date>\d{1,2})(?:st|nd|rd|th)?)? (?P<period>morning|afternoon|evening) to (?:buy|get) (?P<person>[A-Za-z][A-Za-z'-]{0,39})['’]s gift[.!]?", re.IGNORECASE)
_DAYS = ('monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday', 'sunday')
_HOURS = {'morning': 9, 'afternoon': 14, 'evening': 18}


# This milestone recognizes only direct, complete statements about gym time.
_TIME = r"(?P<time>\d{1,2}(?::\d{2})?\s*(?:am|pm))"
_GYM_INTERVAL = re.compile(r"from (?P<start>\d{4}-\d{2}-\d{2})(?: to (?P<end>\d{4}-\d{2}-\d{2}))? I (?:go|went) to the gym at " + _TIME + r"[.!]?", re.I)
_GYM_CHANGE = re.compile(r"I (?:moved|changed) my gym time (?:from (?P<old>\d{1,2}(?::\d{2})?\s*(?:am|pm)) )?to " + _TIME + r" on (?P<start>\d{4}-\d{2}-\d{2})[.!]?", re.I)
_GYM_CORRECTION = re.compile(r"(?:actually,? )?my gym time from (?P<start>\d{4}-\d{2}-\d{2}) was " + _TIME + r",? not (?P<old>\d{1,2}(?::\d{2})?\s*(?:am|pm))[.!]?", re.I)
_GYM_NEXT_WEEK = re.compile(r"(?:also )?from next week I(?:'m| am) shifting gym to (?:mornings|afternoons|evenings),\s*" + _TIME + r"\. (?:Morning|Afternoon|Evening) batch is [A-Za-z ]+[.!]?", re.I)
_GYM_FORGET = re.compile(r"(?:please )?(?:actually )?forget (?:my |about my |what I told you about my )?gym (?:time|schedule)(?: history)?[.!]?", re.I)
_GYM_CURRENT = re.compile(r"what time (?:do I go to the gym(?: these days| now)?|is my gym time(?: now)?)\?", re.I)
_GYM_HISTORY = re.compile(r"what time did I (?:go to the gym|work out) on (?P<date>\d{4}-\d{2}-\d{2})\?", re.I)


def _gym_time(value):
    match = re.fullmatch(r"(\d{1,2})(?::(\d{2}))?\s*(am|pm)", value.strip(), re.I)
    if not match:
        raise ValueError('invalid time')
    hour, minute, suffix = int(match[1]), int(match[2] or 0), match[3].lower()
    if not 1 <= hour <= 12 or minute > 59:
        raise ValueError('invalid time')
    return f"{hour}:{minute:02d} {suffix}" if minute else f"{hour} {suffix}"


def _gym_ingest(db, text, message_id, timestamp):
    if _GYM_FORGET.fullmatch(text):
        db.execute('DELETE FROM gym_times')
        return True
    observed = dt.datetime.fromisoformat(timestamp)
    correction = _GYM_CORRECTION.fullmatch(text)
    if correction:
        start = dt.date.fromisoformat(correction['start']).isoformat()
        old = _gym_time(correction['old'])
        rows = db.execute('SELECT end_date FROM gym_times WHERE start_date=? AND value=? AND valid=1', (start, old)).fetchall()
        if len(rows) != 1:
            return True
        db.execute('UPDATE gym_times SET valid=0 WHERE start_date=? AND value=? AND valid=1', (start, old))
        db.execute('INSERT INTO gym_times (start_date,end_date,value,observed_at,message_id,evidence,precision) VALUES (?,?,?,?,?,?,?)',
                   (start, rows[0]['end_date'], _gym_time(correction['time']), timestamp, message_id, text, 'day'))
        return True
    match = _GYM_INTERVAL.fullmatch(text) or _GYM_CHANGE.fullmatch(text)
    next_week = None if match else _GYM_NEXT_WEEK.fullmatch(text)
    if not match and not next_week:
        return False
    match = match or next_week
    if next_week:
        start = (observed.date() + dt.timedelta(days=7-observed.weekday())).isoformat()
        end = None
    else:
        start = dt.date.fromisoformat(match['start']).isoformat()
        end = match.groupdict().get('end')
        if end:
            end = (dt.date.fromisoformat(end) + dt.timedelta(days=1)).isoformat()
            if end <= start:
                raise ValueError('invalid date interval')
    db.execute('INSERT INTO gym_times (start_date,end_date,value,observed_at,message_id,evidence,precision) VALUES (?,?,?,?,?,?,?)',
               (start, end, _gym_time(match['time']), timestamp, message_id, text, 'day'))
    return True


def _gym_answer(db, question):
    current = _GYM_CURRENT.fullmatch(question.strip())
    historic = _GYM_HISTORY.fullmatch(question.strip())
    if not current and not historic:
        return None
    clock = db.execute("SELECT value FROM state WHERE key='clock'").fetchone()
    if not clock:
        return {'answer': "I don't know.", 'evidence': [], 'trace': []}
    try:
        day = dt.datetime.fromisoformat(clock['value']).date() if current else dt.date.fromisoformat(historic['date'])
    except ValueError:
        return {'answer': "I don't know.", 'evidence': [], 'trace': []}
    if day > dt.datetime.fromisoformat(clock['value']).date():
        return {'answer': "I don't know.", 'evidence': [], 'trace': []}
    rows = db.execute('SELECT * FROM gym_times WHERE valid=1 AND start_date<=? AND (end_date IS NULL OR end_date>?) ORDER BY start_date DESC, observed_at DESC', (day.isoformat(), day.isoformat())).fetchall()
    if not rows:
        return {'answer': "I don't know.", 'evidence': [], 'trace': []}
    # Overlapping claims starting on the same day with different values are ambiguous.
    top = [r for r in rows if r['start_date'] == rows[0]['start_date']]
    if len({r['value'] for r in top}) != 1:
        return {'answer': "I don't know.", 'evidence': [], 'trace': []}
    fact = top[0]
    # A finite later interval does not prove an earlier schedule resumed afterward.
    expired = db.execute('SELECT 1 FROM gym_times WHERE valid=1 AND end_date IS NOT NULL AND start_date>? AND end_date<=? LIMIT 1',
                         (fact['start_date'], day.isoformat())).fetchone()
    if expired:
        return {'answer': "I don't know.", 'evidence': [], 'trace': []}
    return {'answer': f"Your gym time is {fact['value']}." if current else f"Your gym time was {fact['value']}.",
            'evidence': [{'message_id': fact['message_id'], 'text': fact['evidence']}],
            'trace': [{'type': 'memory_lookup', 'message_id': fact['message_id']}]}


# Grounding is deterministic: a candidate is accepted only when independently
# reconstructed from the actual source envelope. No model is called here.
_PERSON = r"[A-Za-z][A-Za-z'-]{0,39}"
_PREF_SOURCE = re.compile(
    r"(?:(?:Ugh, )?almost pinged (?P<previous>" + _PERSON + r") just now\. )?"
    r"(?:Note for future: )?(?:please )?(?:never|don't|do not) (?:message|text|ping) "
    r"(?P<person>" + _PERSON + r") after (?P<cutoff>\d{1,2}(?::\d{2})?\s*(?:am|pm))"
    r"(?:, (?:he|she|they) [A-Za-z -]{1,70})?[.!]?", re.I)
_PREF_QUESTION = re.compile(r"(?:what(?:'s| is) (?:my |the )?(?:rule|preference) (?:about|for) (?:messaging|texting|pinging) |when (?:shouldn't|should not) I (?:message|text|ping) )(?P<person>" + _PERSON + r")\?", re.I)
_PREF_FORGET = re.compile(r"(?:please )?forget (?:my |the )?(?:rule|preference) (?:about|for) (?:messaging|texting|pinging) (?P<person>" + _PERSON + r")[.!]?", re.I)
_EVENT_QUESTION = re.compile(r"(?:when is|what time is|when's) my (?P<term>[A-Za-z][A-Za-z -]{0,35})(?: appointment| event| meeting)\?", re.I)
_EVENT_FORGET = re.compile(r"(?:please )?forget (?:my |the )?(?P<term>[A-Za-z][A-Za-z -]{0,35})(?: appointment| event| meeting)[.!]?", re.I)
_SAFE_TITLE = re.compile(r"[A-Za-z0-9][A-Za-z0-9 .,'&/-]{0,100}")
_RESCHEDULE = re.compile(r"(?:please )?(?:move|reschedule) my (?P<term>[A-Za-z][A-Za-z -]{0,35}) (?:appointment|event|meeting) to (?P<day>monday|tuesday|wednesday|thursday|friday|saturday|sunday)(?: (?:the )?(?P<date>\d{1,2})(?:st|nd|rd|th)?)?,? same time[.!]?", re.I)


def _preference_proposal(text):
    match = _PREF_SOURCE.fullmatch(text.strip())
    if not match or (match['previous'] and match['previous'].casefold() != match['person'].casefold()):
        return None
    try:
        cutoff = _gym_time(match['cutoff'])
    except ValueError:
        return None
    return {'kind': 'preference', 'person': match['person'], 'cutoff': cutoff, 'evidence': text.strip()}


def _validated_preference(message, turn, candidate):
    if message.get('type') != 'chat' or turn not in message.get('turns', []) or turn.get('role') != 'user':
        return None
    text = turn.get('content')
    if not isinstance(text, str):
        return None
    expected = _preference_proposal(text)
    return expected if expected is not None and candidate == expected else None


def _validated_calendar(message, candidate):
    if message.get('type') != 'event' or message.get('op') not in ('add_event', 'update_event'):
        return None
    if message.get('source') not in ('user', 'assistant', 'inbound'):
        return None
    data = message.get('data')
    if not isinstance(data, dict) or data.get('status', 'confirmed') != 'confirmed':
        return None
    event_id, title, start, end = (data.get(k) for k in ('id', 'title', 'start', 'end'))
    if not all(isinstance(v, str) for v in (event_id, title, start, end)) or not event_id or not _SAFE_TITLE.fullmatch(title):
        return None
    try:
        begin, finish = dt.datetime.fromisoformat(start), dt.datetime.fromisoformat(end)
        if begin.tzinfo is None or finish.tzinfo is None or finish <= begin:
            return None
    except ValueError:
        return None
    # Evidence includes only structured fields that actually support this claim.
    expected = {'kind': 'calendar', 'event_id': event_id, 'title': title,
                'start': start, 'end': end}
    return expected if candidate == expected else None


def _calendar_candidate(message):
    data = message.get('data')
    if not isinstance(data, dict):
        return None
    candidate = {'kind': 'calendar', 'event_id': data.get('id'), 'title': data.get('title'),
                 'start': data.get('start'), 'end': data.get('end')}
    return _validated_calendar(message, candidate)


def _format_clock(iso):
    value = dt.datetime.fromisoformat(iso)
    return value.strftime('%A %d %B %Y at %I:%M %p').replace(' 0', ' ').replace(':00 ', ' ').lower()


def _grounded_answer(db, question):
    pref = _PREF_QUESTION.fullmatch(question.strip())
    if pref:
        row = db.execute('SELECT * FROM preferences WHERE person=? COLLATE NOCASE', (pref['person'],)).fetchone()
        if not row: return {'answer': "I don't know.", 'evidence': [], 'trace': []}
        return {'answer': f"Do not message {row['person']} after {row['cutoff']}.",
                'evidence': [{'message_id': row['message_id'], 'text': row['evidence']}],
                'trace': [{'type': 'memory_lookup', 'message_id': row['message_id']}]}
    event = _EVENT_QUESTION.fullmatch(question.strip())
    if event:
        term = event['term'].casefold().strip()
        rows = [r for r in db.execute('SELECT * FROM commitments WHERE status=?', ('confirmed',)).fetchall()
                if re.search(r'(?<![a-z])' + re.escape(term) + r'(?![a-z])', r['title'].casefold())]
        if len(rows) != 1: return {'answer': "I don't know.", 'evidence': [], 'trace': []}
        row = rows[0]
        answer = f"{row['title']} is on {_format_clock(row['start'])}."
        evidence, trace = [], []
        if row['source'] == 'tool':
            trace.append({'type': 'stored_tool_result', 'tool': 'calendar_get_event',
                          'observed_at': row['observed_at'], 'result': json.loads(row['evidence'])})
        else:
            evidence.append({'message_id': row['message_id'], 'text': row['evidence']})
            trace.append({'type': 'memory_lookup', 'message_id': row['message_id']})
        if row['my_response'] in ('accepted', 'tentative', 'declined'):
            answer += f" Your response is {row['my_response']}."
            if row['rsvp_source'] == 'tool':
                trace.append({'type': 'stored_tool_result', 'tool': 'calendar_get_event',
                              'observed_at': row['rsvp_observed_at'], 'result': json.loads(row['rsvp_evidence'])})
            elif row['rsvp_message_id'] and row['rsvp_message_id'] != row['message_id']:
                evidence.append({'message_id': row['rsvp_message_id'], 'text': row['rsvp_evidence']})
                trace.append({'type': 'memory_lookup', 'message_id': row['rsvp_message_id']})
            elif row['rsvp_message_id']:
                # The event and RSVP came from the same message; include the supported RSVP field.
                evidence[0]['text'] += ' ' + row['rsvp_evidence']
        return {'answer': answer, 'evidence': evidence, 'trace': trace}
    return None


class MemorySystem:
    def __init__(self) -> None:
        self.path = os.environ.get('MEMORA_DB_PATH', '/tmp/memora-memory.sqlite3')
        self.lock = threading.RLock()
        with self._db() as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS receipts (message_id TEXT PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS facts (
                    person TEXT PRIMARY KEY COLLATE NOCASE,
                    idea TEXT NOT NULL, message_id TEXT NOT NULL,
                    observed_at TEXT NOT NULL, evidence TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS preferences (
                    person TEXT PRIMARY KEY COLLATE NOCASE, cutoff TEXT NOT NULL,
                    message_id TEXT NOT NULL, observed_at TEXT NOT NULL, source TEXT NOT NULL, evidence TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS commitments (
                    event_id TEXT PRIMARY KEY, title TEXT NOT NULL, start TEXT NOT NULL, end TEXT NOT NULL,
                    status TEXT NOT NULL, message_id TEXT NOT NULL, observed_at TEXT NOT NULL, source TEXT NOT NULL, evidence TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS gym_times (
                    start_date TEXT NOT NULL, end_date TEXT, value TEXT NOT NULL,
                    observed_at TEXT NOT NULL, message_id TEXT NOT NULL, evidence TEXT NOT NULL,
                    precision TEXT NOT NULL, valid INTEGER NOT NULL DEFAULT 1
                );
            ''')
            columns = {row['name'] for row in db.execute('PRAGMA table_info(commitments)')}
            for name in ('my_response', 'rsvp_message_id', 'rsvp_observed_at', 'rsvp_source', 'rsvp_evidence'):
                if name not in columns:
                    db.execute(f'ALTER TABLE commitments ADD COLUMN {name} TEXT')
            # Older versions encoded the user's decline as an event status.
            db.execute("""UPDATE commitments SET my_response='declined', rsvp_message_id=message_id,
                       rsvp_observed_at=observed_at, rsvp_source=source, rsvp_evidence=evidence,
                       status='confirmed' WHERE status='declined'""")
            evidence_retrieval.initialize(db)
            social_plans.initialize(db)
            family_travel.initialize(db)
            messaging.initialize(db)

    def _db(self):
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        return db

    def reset(self) -> None:
        with self.lock, self._db() as db:
            db.execute('DELETE FROM facts')
            db.execute('DELETE FROM gym_times')
            db.execute('DELETE FROM preferences')
            db.execute('DELETE FROM commitments')
            db.execute('DELETE FROM excerpts')
            db.execute('DELETE FROM social_plans')
            messaging.reset(db)
            family_travel.reset(db)
            db.execute('DELETE FROM receipts')
            db.execute('DELETE FROM state')

    def add_message(self, message: dict) -> None:
        message_id, timestamp = message['id'], message['ts']
        # Validate the supplied clock before committing any part of the message.
        parsed = dt.datetime.fromisoformat(timestamp)
        if parsed.tzinfo is None:
            raise ValueError('message timestamp requires a timezone')
        with self.lock, self._db() as db:
            if db.execute('SELECT 1 FROM receipts WHERE message_id=?', (message_id,)).fetchone():
                return
            db.execute('INSERT INTO receipts VALUES (?)', (message_id,))
            last = db.execute("SELECT value FROM state WHERE key='clock'").fetchone()
            if not last or parsed >= dt.datetime.fromisoformat(last['value']):
                db.execute("INSERT OR REPLACE INTO state VALUES ('clock', ?)", (timestamp,))
            if message.get('type') == 'event':
                evidence_retrieval.ingest_work_event(db, message)
                messaging.ingest_event(db, message)
                data = message.get('data', {})
                op = message.get('op')
                if isinstance(data, dict) and message.get('source') in ('user', 'assistant', 'inbound'):
                    event_id = data.get('id')
                    previous = db.execute('SELECT * FROM commitments WHERE event_id=?', (event_id,)).fetchone() if isinstance(event_id, str) else None
                    # RSVP operations describe the acting user only when the source is the user or assistant.
                    if op == 'rsvp_event':
                        response = data.get('response')
                        if (previous and message.get('source') in ('user', 'assistant') and
                            set(data).issubset({'id', 'response', 'note'}) and response in ('accepted', 'tentative', 'declined') and
                            (not previous['rsvp_observed_at'] or timestamp >= previous['rsvp_observed_at'])):
                            evidence = json.dumps({'id': event_id, 'response': response}, ensure_ascii=False)
                            db.execute('UPDATE commitments SET my_response=?, rsvp_message_id=?, rsvp_observed_at=?, rsvp_source=?, rsvp_evidence=? WHERE event_id=?',
                                       (response, message_id, timestamp, message['source'], evidence, event_id))
                    elif op == 'cancel_event' or (op == 'update_event' and data.get('status') == 'cancelled'):
                        if previous and timestamp >= previous['observed_at']:
                            evidence = json.dumps({'id': event_id, 'status': 'cancelled'}, ensure_ascii=False)
                            db.execute("UPDATE commitments SET status='cancelled', message_id=?, observed_at=?, source=?, evidence=? WHERE event_id=?",
                                       (message_id, timestamp, message['source'], evidence, event_id))
                    else:
                        candidate = _calendar_candidate(message)
                        if candidate is None and op == 'update_event' and previous and timestamp >= previous['observed_at']:
                            db.execute('DELETE FROM commitments WHERE event_id=?', (event_id,))
                        if candidate and (not previous or timestamp >= previous['observed_at']):
                            evidence = json.dumps({k: candidate[k] for k in ('title', 'start', 'end')}, ensure_ascii=False)
                            db.execute("""INSERT INTO commitments (event_id,title,start,end,status,message_id,observed_at,source,evidence)
                                VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(event_id) DO UPDATE SET title=excluded.title,
                                start=excluded.start,end=excluded.end,status=excluded.status,message_id=excluded.message_id,
                                observed_at=excluded.observed_at,source=excluded.source,evidence=excluded.evidence""",
                                (candidate['event_id'], candidate['title'], candidate['start'], candidate['end'],
                                 'confirmed', message_id, timestamp, message['source'], evidence))
                            response = data.get('my_response')
                            if response in ('accepted', 'tentative', 'declined') and (not previous or not previous['rsvp_observed_at'] or timestamp >= previous['rsvp_observed_at']):
                                rsvp_evidence = json.dumps({'id': event_id, 'my_response': response}, ensure_ascii=False)
                                db.execute('UPDATE commitments SET my_response=?, rsvp_message_id=?, rsvp_observed_at=?, rsvp_source=?, rsvp_evidence=? WHERE event_id=?',
                                           (response, message_id, timestamp, message['source'], rsvp_evidence, event_id))
                return
            if message.get('type') != 'chat':
                return
            for turn in message.get('turns', []):
                if turn.get('role') != 'user' or not isinstance(turn.get('content'), str):
                    continue
                text = turn['content'].strip()
                if evidence_retrieval.ingest_work_chat(db, text, message_id, timestamp):
                    continue
                if evidence_retrieval.ingest_social_suggestion(db, text, message_id, timestamp):
                    continue
                if messaging.ingest_chat(db, text, message_id, timestamp):
                    continue
                if family_travel.ingest(db, text, message_id, timestamp):
                    continue
                if social_plans.ingest(db, text, message_id, timestamp):
                    continue
                if evidence_retrieval.ingest(db, text, message_id, timestamp):
                    continue
                forget_pref = _PREF_FORGET.fullmatch(text)
                if forget_pref:
                    db.execute('DELETE FROM preferences WHERE person=? COLLATE NOCASE', (forget_pref['person'],))
                    continue
                forget_event = _EVENT_FORGET.fullmatch(text)
                if forget_event:
                    term = forget_event['term'].casefold().strip()
                    for row in db.execute('SELECT event_id, title FROM commitments').fetchall():
                        if re.search(r'(?<![a-z])' + re.escape(term) + r'(?![a-z])', row['title'].casefold()):
                            db.execute('DELETE FROM commitments WHERE event_id=?', (row['event_id'],))
                    continue
                proposed = _preference_proposal(text)
                preference = _validated_preference(message, turn, proposed)
                if preference:
                    db.execute('INSERT OR REPLACE INTO preferences VALUES (?,?,?,?,?,?)',
                               (preference['person'], preference['cutoff'], message_id, timestamp, 'user', preference['evidence']))
                    continue
                if _gym_ingest(db, text, message_id, timestamp):
                    continue
                forget = _FORGET.fullmatch(text)
                if forget:
                    person = forget.group('person')
                    if person:
                        db.execute('DELETE FROM facts WHERE person=? COLLATE NOCASE', (person,))
                    else:
                        db.execute('DELETE FROM facts')
                    continue
                match = _GIFT.fullmatch(text)
                if match:
                    db.execute('INSERT OR REPLACE INTO facts VALUES (?, ?, ?, ?, ?)',
                               (match.group('person'), match.group('idea').strip(), message_id, timestamp, text))

    def answer(self, question: str) -> dict:
        match = _QUESTION.fullmatch(question.strip())
        with self.lock, self._db() as db:
            work = evidence_retrieval.answer_work(db, question)
            if work is not None:
                return work
            travel = family_travel.answer(db, question)
            if travel is not None:
                return travel
            social = social_plans.answer(db, question)
            if social is not None:
                return social
            grounded = _grounded_answer(db, question)
            if grounded is not None:
                return grounded
            gym_answer = _gym_answer(db, question)
            if gym_answer is not None:
                return gym_answer
            fact = db.execute('SELECT * FROM facts WHERE person=? COLLATE NOCASE',
                              (match.group('person'),)).fetchone() if match else None
            if not fact:
                fallback = evidence_retrieval.answer(db, question)
                return fallback if fallback is not None else {'answer': "I don't know.", 'evidence': [], 'trace': []}
            return {'answer': f"You were thinking of {fact['idea']} for {fact['person']}'s gift.",
                    'evidence': [{'message_id': fact['message_id'], 'text': fact['evidence']}],
                    'trace': [{'type': 'memory_lookup', 'message_id': fact['message_id']}]}

    @staticmethod
    def _call(url: str, name: str, args: dict):
        request = urllib.request.Request(url.rstrip('/') + '/' + name,
            data=json.dumps(args).encode(), headers={'Content-Type': 'application/json'}, method='POST')
        with urllib.request.urlopen(request, timeout=8) as response:
            result = json.load(response)
        if 'error' in result or 'result' not in result:
            raise ValueError('tool returned an error')
        return result['result']

    def _reschedule(self, match, world):
        trace = []
        if not world.get('tools_url'):
            return {'reply': "Calendar tools are unavailable.", 'trace': trace}
        with self.lock, self._db() as db:
            term = match['term'].casefold().strip()
            rows = [r for r in db.execute("SELECT * FROM commitments WHERE status IN ('confirmed','uncertain')").fetchall()
                    if re.search(r'(?<![a-z])' + re.escape(term) + r'(?![a-z])', r['title'].casefold())]
            clock = db.execute("SELECT value FROM state WHERE key='clock'").fetchone()
            if not rows or not clock:
                return {'reply': "I can't identify a remembered event to reschedule.", 'trace': trace}
            if len(rows) != 1:
                return {'reply': "The remembered event is ambiguous, so I couldn't reschedule it.", 'trace': trace}
            row = rows[0]
            now = dt.datetime.fromisoformat(clock['value'])
            target = now.date() + dt.timedelta(days=(_DAYS.index(match['day'].lower()) - now.weekday()) % 7)
            if match['date'] and target.day != int(match['date']):
                return {'reply': "I can't determine the requested date safely.", 'trace': trace}
            trace.append({'type': 'memory_lookup', 'source': 'tool'} if row['source'] == 'tool' else
                         {'type': 'memory_lookup', 'message_id': row['message_id']})

            def store_verified(event):
                tool_evidence = {k: event[k] for k in ('id', 'start', 'end', 'status')}
                db.execute("UPDATE commitments SET start=?, end=?, status=?, message_id='', observed_at=?, source='tool', evidence=? WHERE event_id=?",
                           (event['start'], event['end'], event['status'], clock['value'],
                            json.dumps(tool_evidence, ensure_ascii=False), row['event_id']))
                db.commit()

            def call(name, args):
                try:
                    result = self._call(world['tools_url'], name, args)
                except urllib.error.HTTPError as error:
                    trace.append({'tool': name, 'ok': False})
                    if name == 'calendar_get_event' and error.code == 400:
                        raise LookupError('calendar event unavailable') from error
                    raise
                except (OSError, ValueError, KeyError, TypeError, urllib.error.URLError):
                    trace.append({'tool': name, 'ok': False})
                    raise
                if isinstance(result, dict):
                    safe = {k: result.get(k) for k in ('id', 'status', 'start', 'end') if k in result}
                else:
                    safe = {'count': len(result)} if isinstance(result, list) else {}
                trace.append({'tool': name, 'ok': True, 'result': safe})
                return result

            try:
                live = call('calendar_get_event', {'event_id': row['event_id']})
                if live.get('status') == 'cancelled' or live.get('my_response') == 'declined':
                    return {'reply': "That event is cancelled or declined, so I couldn't reschedule it.", 'trace': trace}
                title = live.get('title', '')
                if not re.search(r'(?<![a-z])' + re.escape(term) + r'(?![a-z])', title.casefold()):
                    return {'reply': "The calendar event no longer matches the request.", 'trace': trace}
                start, end = dt.datetime.fromisoformat(live['start']), dt.datetime.fromisoformat(live['end'])
                if start.tzinfo is None or end.tzinfo is None or end <= start:
                    raise ValueError('invalid calendar time')
                # List a bounded window; a capped result could hide an ambiguous match.
                window_start = min(now.date(), start.date(), target) - dt.timedelta(days=30)
                window_end = max(now.date(), start.date(), target) + dt.timedelta(days=31)
                zone = now.tzinfo
                events = call('calendar_list_events', {'start': dt.datetime.combine(window_start, dt.time.min, zone).isoformat(),
                                                       'end': dt.datetime.combine(window_end, dt.time.min, zone).isoformat(), 'limit': 50})
                if not isinstance(events, list) or len(events) >= 50:
                    return {'reply': "The calendar results are incomplete, so I can't resolve the event safely.", 'trace': trace}
                matches = [e for e in events if e.get('status') != 'cancelled' and e.get('my_response') != 'declined'
                           and re.search(r'(?<![a-z])' + re.escape(term) + r'(?![a-z])', str(e.get('title', '')).casefold())]
                if len(matches) != 1 or matches[0].get('id') != row['event_id']:
                    return {'reply': "The calendar event is missing or ambiguous, so I couldn't reschedule it.", 'trace': trace}
                desired_start = dt.datetime.combine(target, start.timetz())
                desired_end = desired_start + (end - start)
                if live.get('id') != row['event_id'] or live.get('status') != 'confirmed':
                    return {'reply': "I couldn't verify the calendar event.", 'trace': trace}
                if desired_start == start and desired_end == end:
                    store_verified(live)
                    return {'reply': f"The event is already set for {start.isoformat()}.", 'trace': trace}
                if desired_start <= now:
                    return {'reply': "The requested time has already passed.", 'trace': trace}
                # A write can succeed even if its response or verification is lost.
                db.execute("UPDATE commitments SET status='uncertain' WHERE event_id=?", (row['event_id'],))
                db.commit()
                call('calendar_update_event', {'event_id': row['event_id'], 'start': desired_start.isoformat(),
                                                'end': desired_end.isoformat()})
                verified = call('calendar_get_event', {'event_id': row['event_id']})
                if (verified.get('id') != row['event_id'] or verified.get('status') != 'confirmed' or
                    verified.get('my_response') == 'declined' or
                    dt.datetime.fromisoformat(verified['start']) != desired_start or
                    dt.datetime.fromisoformat(verified['end']) != desired_end):
                    return {'reply': "I couldn't verify the calendar change.", 'trace': trace}
                try:
                    store_verified(verified)
                except sqlite3.Error:
                    db.rollback()
                    return {'reply': "The calendar changed, but I couldn't save the verified result; please check it.", 'trace': trace}
                return {'reply': f"Rescheduled the event to {desired_start.isoformat()}.", 'trace': trace}
            except LookupError:
                return {'reply': "The remembered calendar event is missing or inaccessible, so I couldn't reschedule it.", 'trace': trace}
            except (OSError, ValueError, KeyError, TypeError, urllib.error.URLError):
                return {'reply': "I couldn't confirm the calendar event or update; please check before retrying.", 'trace': trace}

    def act(self, request: str, world: dict) -> dict:
        if messaging.recognizes(request):
            return messaging.run(self, request, world)
        if scheduling.recognizes(request):
            return scheduling.run(self, request, world)
        with self.lock, self._db() as db:
            guard = social_plans.guard(db, request)
            if guard is not None:
                return guard
        reschedule = _RESCHEDULE.fullmatch(request.strip())
        if reschedule:
            return self._reschedule(reschedule, world)
        match = _REQUEST.fullmatch(request.strip())
        if not match or not world.get('tools_url'):
            return {'reply': "I can't safely complete that request.", 'trace': []}
        with self.lock, self._db() as db:
            fact = db.execute('SELECT * FROM facts WHERE person=? COLLATE NOCASE',
                              (match.group('person'),)).fetchone()
            clock = db.execute("SELECT value FROM state WHERE key='clock'").fetchone()
            if not fact or not clock:
                return {'reply': "I don't have enough information to set that reminder.", 'trace': []}
            now = dt.datetime.fromisoformat(clock['value'])
            days = (_DAYS.index(match.group('day').lower()) - now.weekday()) % 7
            target = now.date() + dt.timedelta(days=days)
            if match.group('date') and target.day != int(match.group('date')):
                return {'reply': "I can't determine the requested date safely.", 'trace': []}
            due = dt.datetime.combine(target, dt.time(_HOURS[match.group('period').lower()]), now.tzinfo)
            if due <= now:
                return {'reply': "The requested reminder time has already passed.", 'trace': []}
            text = f"Buy {fact['person']}'s gift: {fact['idea']}"
            trace = [{'type': 'memory_lookup', 'message_id': fact['message_id']}]
            try:
                existing = self._call(world['tools_url'], 'reminders_list', {'status': 'open'})
                trace.append({'tool': 'reminders_list', 'ok': True})
                if not isinstance(existing, list):
                    raise ValueError('invalid reminder list')
                matching = [r for r in existing if r.get('text', '').casefold() == text.casefold()
                            and dt.datetime.fromisoformat(r['due']) == due]
                if matching:
                    trace.append({'tool': 'reminders_create', 'status': 'already_exists'})
                    return {'reply': f"That reminder is already set for {due.isoformat()}.", 'trace': trace}
                if len(existing) >= 50:
                    return {'reply': "The reminder list may be incomplete, so I haven't created another reminder.", 'trace': trace}
                created = self._call(world['tools_url'], 'reminders_create', {'text': text, 'due': due.isoformat()})
                trace.append({'tool': 'reminders_create', 'ok': True, 'id': created.get('id')})
                checked = self._call(world['tools_url'], 'reminders_list', {'status': 'open'})
                verified = any(r.get('id') == created.get('id') and r.get('text') == text
                               and dt.datetime.fromisoformat(r['due']) == due for r in checked)
                trace.append({'tool': 'reminders_list', 'verified': verified})
                if not verified:
                    return {'reply': "I couldn't verify that the reminder was created.", 'trace': trace}
                return {'reply': f"Reminder set for {due.isoformat()}: {text}.", 'trace': trace}
            except (OSError, ValueError, KeyError, TypeError, urllib.error.URLError):
                return {'reply': "I couldn't confirm the reminder. Please check before retrying.", 'trace': trace}
