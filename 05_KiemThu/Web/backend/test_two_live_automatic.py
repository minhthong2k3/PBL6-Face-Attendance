"""Mirrored two-employee kiosk tests, with temporary SQLite and synthetic AI outputs."""
import unittest
from datetime import timedelta

from test_kiosk_auto_mixed import MixedAutoKioskTests as _Base
from test_early_tracks import Harness, face


class TwoEmployeeAttendance(unittest.TestCase):
    setUp = _Base.setUp

    def new_session(self, offset=0):
        self.h = Harness(recorder=self.recorder, employees=[self.a,self.b,self.c], evidence=self.image)
        self.service._session = self.h.session
        self.h.session.cancel()
        self.h.anchor+=timedelta(seconds=offset)
        return self.h.session.start('AUTO')['session_id']

    def assert_saved(self, sid, expected):
        state = self.service.status()
        committed = [r for r in state['results'] if r['status']=='COMMITTED']
        self.assertCountEqual([(r['identity'],r['action']) for r in committed], expected)
        with self.store.connect() as db:
            rows = db.execute("""SELECT k.employee_id,e.action,k.event_id,e.employee_id,k.jpeg FROM kiosk_evidence k
                JOIN attendance_events e ON k.event_id=e.event_id WHERE k.session_id=?""",(sid,)).fetchall()
        self.assertCountEqual([(r[0],r[1]) for r in rows], expected)
        self.assertCountEqual([r[2] for r in rows], [r['event_id'] for r in committed])
        self.assertTrue(all(r[0]==r[3] and r[4]==self.image for r in rows))

    def schedule(self):
        configured=self.engine.set_schedule("2026-11-02", [
            dict(name="shift",in_open="07:00",in_close="07:01",work_start="07:01",
                 work_end="07:02",out_open="07:02",out_close="07:03")])
        self.assertEqual(configured["status"],"accepted")

    def test_both_enter_and_leave_with_reversed_detection_order_and_no_repeat(self):
        self.schedule()
        for offset,action in [(0,'IN'),(120,'OUT')]:
            sid=self.new_session(offset)
            for i in range(16):
                self.h.frame(.05+i*.34, self.faces[::-1] if (i+offset//120)%2 else self.faces)
            self.assertTrue(self.service.status()['ended_early'])
            self.assert_saved(sid,[(self.a,action),(self.b,action)])
        self.assertEqual(len(self.engine.list_events()),4)
        for person in (self.a,self.b):
            self.assertEqual(self.engine.summary(person,"2026-11-02")['credit'],1)

    def test_partial_arrival_quality_recovers_without_repeating_first_person(self):
        self.schedule()
        sid=self.new_session()
        a,b=self.faces
        for i in range(15):
            t=.08+i*.33
            f=[a, b if i>5 else dict(b, quality=False)]
            self.h.frame(t,f)
            if i==5:
                self.assertTrue(self.service.status()['busy'])
                self.assert_saved(sid,[(self.a,'IN')])
        self.assert_saved(sid,[(self.a,'IN'),(self.b,'IN')])

    def test_different_person_on_phone_never_creates_an_event_or_evidence(self):
        self.schedule()
        sid=self.new_session()
        for i in range(45):
            pair = [face(self.a,.94,x=360),face(self.b,.0003 if i%2 else .03,x=60)]
            self.h.frame(.08+i*.28, pair[::-1] if i%2 else pair)
        self.assert_saved(sid,[(self.a,'IN')])
        self.assertEqual(len(self.engine.list_events()),1)
        self.assertEqual(self.engine.summary(self.b,"2026-11-02")['credit'],0)
        self.assertTrue(any(r['identity']==self.b and r['status']=='BLOCKED' for r in self.service.status()['results']))


del _Base  # Do not make unittest rediscover tests imported as helpers.

