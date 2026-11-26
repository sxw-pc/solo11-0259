import json,tempfile,unittest
from pathlib import Path
import flowcourt
from flowcourt import priority,queue,budget
from flowcourt.store import connect,one,replay
ROOT=Path(__file__).resolve().parents[1]
MODULES={'priority':priority,'queue':queue,'budget':budget}
def fixture(db,name,module):
    return [MODULES[x.get('subsystem',module)].run(db,x) for x in json.loads((ROOT/'fixtures'/name).read_text(encoding='utf8'))]
class FlowBusiness(unittest.TestCase):
    def setUp(self):self.tmp=tempfile.TemporaryDirectory();self.path=Path(self.tmp.name)/'db.sqlite';self.db=connect(self.path)
    def tearDown(self):self.db.close();self.tmp.cleanup()
    def priority(self):fixture(self.db,'priority_normal.json','priority')
    def queued(self):self.priority();fixture(self.db,'queue_normal.json','queue')
    def base(self):self.queued();fixture(self.db,'budget_normal.json','budget')
    def test_all_six_fixtures_and_replay(self):
        self.base()
        self.assertEqual(one(self.db,"SELECT state FROM borrow_ledger WHERE id='l3-borrow'")['state'],'returned')
        fixture(self.db,'priority_failure.json','priority');fixture(self.db,'queue_failure.json','queue');fixture(self.db,'budget_failure.json','budget')
        self.assertTrue(replay(self.path)['verified'])
    def test_priority_exception_changes_dispatch_order(self):
        self.queued()
        self.assertEqual(one(self.db,"SELECT ticket FROM dispatch_leases WHERE id='l1'")['ticket'],'t1')
        self.assertEqual(one(self.db,"SELECT ticket FROM dispatch_leases WHERE id='l2'")['ticket'],'t2')
    def test_exception_expiry_reclassifies_waiting_ticket(self):
        self.priority()
        queue.run(self.db,{'op':'seat','event_id':'seat','id':'seat','capacity':2,'generation':1})
        queue.run(self.db,{'op':'submit','event_id':'t','id':'t','tenant':'a','action':'write','body':{},'deadline':80,'at':5,'exception':'urgent-a'})
        self.assertEqual(queue.run(self.db,{'op':'dispatch','event_id':'l','id':'l','seat':'seat','holder':'w','at':26,'expires':40})['decision'],'exception_expired')
        self.assertEqual(one(self.db,"SELECT status FROM request_tickets WHERE id='t'")['status'],'reclassify')
    def test_contract_shrink_reclassifies_only_waiting_ticket(self):
        self.queued()
        queue.run(self.db,{'op':'submit','event_id':'t3','id':'t3','tenant':'a','action':'write','body':{},'deadline':80,'at':15})
        result=priority.run(self.db,{'op':'contract','event_id':'shrink','tenant':'a','generation':2,'share':0,'priority':1,'expires':100,'at':16,'approver':'platform'})
        self.assertTrue(result['reclassify'])
        self.assertEqual(one(self.db,"SELECT status FROM request_tickets WHERE id='t3'")['status'],'reclassify')
        self.assertEqual(one(self.db,"SELECT status FROM request_tickets WHERE id='t1'")['status'],'dispatched')
    def test_borrow_ledger_and_completion_conserve_pool(self):
        self.base()
        self.assertEqual(one(self.db,"SELECT available FROM burst_pools WHERE id='pool-b'")['available'],1)
        self.assertEqual(one(self.db,"SELECT status FROM dispatch_leases WHERE id='l3'")['status'],'complete')
        self.assertEqual(budget.run(self.db,{'op':'complete','event_id':'repeat','id':'repeat','lease':'l3','attempt':1,'holder':'worker-3','result':'success','at':17})['decision'],'receipt_denied')
        self.assertEqual(one(self.db,"SELECT available FROM burst_pools WHERE id='pool-b'")['available'],1)
    def test_donor_cannot_lend_occupied_or_double_pooled_share(self):
        self.queued()
        self.assertEqual(budget.run(self.db,{'op':'pool','event_id':'pool-one','id':'p1','donor':'b','capacity':2,'start':1,'expires':70})['decision'],'donor_share_in_use')
        self.assertEqual(budget.run(self.db,{'op':'pool','event_id':'pool-one2','id':'p1','donor':'b','capacity':1,'start':1,'expires':70})['decision'],'pool_open')
        self.assertEqual(budget.run(self.db,{'op':'pool','event_id':'pool-two','id':'p2','donor':'b','capacity':1,'start':1,'expires':70})['decision'],'donor_share_in_use')
    def test_donor_cannot_use_share_already_reserved_for_borrower(self):
        self.priority()
        queue.run(self.db,{'op':'seat','event_id':'seat','id':'seat','capacity':2,'generation':1})
        self.assertEqual(budget.run(self.db,{'op':'pool','event_id':'pool','id':'p','donor':'a','capacity':1,'start':1,'expires':70})['decision'],'pool_open')
        queue.run(self.db,{'op':'submit','event_id':'b','id':'b','tenant':'b','action':'write','body':{},'deadline':80,'at':5})
        queue.run(self.db,{'op':'submit','event_id':'a','id':'a','tenant':'a','action':'write','body':{},'deadline':80,'at':5})
        result=queue.run(self.db,{'op':'dispatch','event_id':'dispatch-a','id':'dispatch-a','seat':'seat','holder':'w','at':10,'expires':30})
        self.assertEqual((result['decision'],result['ticket']),('dispatched','b'))
        self.assertEqual(one(self.db,"SELECT status FROM request_tickets WHERE id='a'")['status'],'waiting')
    def test_revoked_donor_contract_freezes_borrow_pool(self):
        self.priority()
        queue.run(self.db,{'op':'seat','event_id':'seat','id':'seat','capacity':2,'generation':1})
        budget.run(self.db,{'op':'pool','event_id':'pool','id':'p','donor':'a','capacity':1,'start':1,'expires':70})
        priority.run(self.db,{'op':'revoke','event_id':'revoke','tenant':'a','generation':2})
        priority.run(self.db,{'op':'contract','event_id':'b-share','tenant':'b','generation':2,'share':1,'priority':1,'expires':100,'at':4,'approver':'platform'})
        self.assertEqual(one(self.db,"SELECT state FROM burst_pools WHERE id='p'")['state'],'frozen')
        queue.run(self.db,{'op':'submit','event_id':'b1','id':'b1','tenant':'b','action':'write','body':{},'deadline':80,'at':5})
        queue.run(self.db,{'op':'dispatch','event_id':'dispatch-b1','id':'dispatch-b1','seat':'seat','holder':'w','at':10,'expires':30})
        queue.run(self.db,{'op':'submit','event_id':'b2','id':'b2','tenant':'b','action':'write','body':{},'deadline':80,'at':11})
        self.assertEqual(queue.run(self.db,{'op':'dispatch','event_id':'dispatch-b2','id':'dispatch-b2','seat':'seat','holder':'w2','at':12,'expires':30,'pool':'p'})['decision'],'share_exhausted')
    def test_ticket_identity_conflict(self):
        self.queued()
        self.assertEqual(queue.run(self.db,{'op':'submit','event_id':'dup','id':'t1','tenant':'a','action':'write','body':{'item':999},'deadline':80,'at':12})['decision'],'ticket_identity_conflict')
    def test_timeout_and_retry_fence_late_receipt(self):
        self.queued()
        self.assertEqual(budget.run(self.db,{'op':'timeout','event_id':'timeout','lease':'l1','at':31})['decision'],'timed_out')
        self.assertEqual(queue.run(self.db,{'op':'retry','event_id':'retry','ticket':'t1','at':32})['attempt'],2)
        self.assertEqual(budget.run(self.db,{'op':'complete','event_id':'late','id':'late','lease':'l1','attempt':1,'holder':'worker-1','result':'success','at':32})['decision'],'receipt_denied')
    def test_slot_capacity_blocks_oversubscription(self):
        self.queued()
        queue.run(self.db,{'op':'submit','event_id':'t3','id':'t3','tenant':'a','action':'write','body':{},'deadline':80,'at':15})
        self.assertEqual(queue.run(self.db,{'op':'dispatch','event_id':'l3','id':'l3','seat':'seat-1','holder':'worker-3','at':16,'expires':30})['decision'],'seat_full')
    def test_freeze_pool_preserves_outstanding_borrow(self):
        self.queued()
        budget.run(self.db,{'op':'pool','event_id':'pool','id':'p','donor':'b','capacity':1,'start':1,'expires':70})
        budget.run(self.db,{'op':'complete','event_id':'done-b','id':'done-b','lease':'l2','attempt':1,'holder':'worker-2','result':'success','at':12})
        queue.run(self.db,{'op':'submit','event_id':'t3','id':'t3','tenant':'a','action':'write','body':{},'deadline':80,'at':13})
        queue.run(self.db,{'op':'dispatch','event_id':'l3','id':'l3','seat':'seat-1','holder':'worker-3','at':14,'expires':30,'pool':'p'})
        self.assertEqual(budget.run(self.db,{'op':'freeze_pool','event_id':'f','id':'p','generation':2})['outstanding'],1)
    def test_module_source(self):self.assertEqual(Path(flowcourt.__file__).resolve().parents[1],ROOT)
print('module_file',flowcourt.__file__)
