import json,tempfile,unittest
from pathlib import Path
from flowcourt import priority,queue,budget,acceptor
from flowcourt.store import connect,one,many,replay
from flowcourt.queue import digest
ROOT=Path(__file__).resolve().parents[1]
MODULES={'priority':priority,'queue':queue,'budget':budget,'acceptor':acceptor}
def fixture(db,name,module):
    return [MODULES[x.get('subsystem',module)].run(db,x) for x in json.loads((ROOT/'fixtures'/name).read_text(encoding='utf8'))]
class WriteClaimBase(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.path=Path(self.tmp.name)/'db.sqlite';self.db=connect(self.path)
        fixture(self.db,'priority_normal.json','priority');fixture(self.db,'queue_normal.json','queue')
        self.body_hash=one(self.db,"SELECT body_hash FROM request_tickets WHERE id='t1'")['body_hash']
    def tearDown(self):self.db.close();self.tmp.cleanup()
    def inject_applied(self,event='e29',at=29):
        return acceptor.run(self.db,{'op':'inject_effect','event_id':event,'ticket':'t1','action':'write','body_hash':self.body_hash,'lease':'l1','attempt':1,'holder':'worker-1','at':at})
    def inject_void(self,event='v29',at=29):
        return acceptor.run(self.db,{'op':'inject_void','event_id':event,'ticket':'t1','action':'write','body_hash':self.body_hash,'lease':'l1','attempt':1,'at':at})
    def timeout31(self,event='to31'):
        return budget.run(self.db,{'op':'timeout','event_id':event,'lease':'l1','at':31})
    def late_success(self,event='late31'):
        return budget.run(self.db,{'op':'complete','event_id':event,'id':event,'lease':'l1','attempt':1,'holder':'worker-1','result':'success','at':31})
    def credential_l1(self,at=33):
        out=acceptor.run(self.db,{'op':'issue_credential','event_id':'ic','ticket':'t1','lease':'l1','attempt':1,'at':at})
        self.assertEqual(out['decision'],'credential_issued');return out['credential']
    def effect_rows(self):
        wid=acceptor.write_id('t1','write',self.body_hash)
        return many(self.db,'SELECT * FROM acceptance_effects WHERE write_id=? ORDER BY rowid',(wid,))
class RenewalRouteTests(WriteClaimBase):
    def test_late_applied_effect_is_claimed_and_unique(self):
        self.assertEqual(self.inject_applied()['decision'],'effect_recorded')
        self.assertEqual(queue.run(self.db,{'op':'grant','event_id':'g','ticket':'t1','mode':'renew','at':30})['decision'],'grant_active')
        self.assertEqual(self.timeout31()['decision'],'timed_out')
        self.assertEqual(self.late_success()['decision'],'receipt_denied')
        # t=32: 票据级续办授权 -> 先入队，领到条件执行权
        r=queue.run(self.db,{'op':'retry','event_id':'r32','ticket':'t1','at':32})
        self.assertEqual((r['decision'],r['attempt'],r['lease_kind']),('retry_queued',2,'conditional'))
        # t=33: 可验证受理凭证到达，认领 t=29 已生效的唯一业务效果
        cred=self.credential_l1()
        self.assertEqual(budget.run(self.db,{'op':'confirm_credential','event_id':'cc','credential':cred,'at':33})['decision'],'evidence_claimed')
        # 迟到消息只改变知识状态：重复确认为幂等，不能覆盖新轮凭证
        self.assertEqual(budget.run(self.db,{'op':'confirm_credential','event_id':'cc2','credential':cred,'at':34})['decision'],'evidence_duplicate')
        # 已认领首份效果后，重试裁决改为拒绝
        self.assertEqual(queue.run(self.db,{'op':'retry','event_id':'r33','ticket':'t1','at':33})['decision'],'retry_denied')
        # 旧执行权不能对该写入再产生效果；整个写入身份仅一次有效效果
        self.assertEqual(acceptor.run(self.db,{'op':'submit_write','event_id':'oldw','lease':'l1','attempt':1,'holder':'worker-1','action':'write','body_hash':self.body_hash,'at':33})['decision'],'duplicate_effect')
        rows=self.effect_rows();self.assertEqual(len(rows),1);self.assertEqual(rows[0]['verdict'],'applied');self.assertEqual(rows[0]['lease'],'l1')
        self.assertEqual(one(self.db,"SELECT status FROM request_tickets WHERE id='t1'")['status'],'claimed')
        self.assertTrue(replay(self.path)['verified'])
    def test_conditional_lease_requires_credential_and_can_claim_first_effect(self):
        self.inject_applied()
        queue.run(self.db,{'op':'grant','event_id':'g','ticket':'t1','mode':'renew','at':30})
        self.timeout31()
        queue.run(self.db,{'op':'retry','event_id':'r32','ticket':'t1','at':32})
        d=queue.run(self.db,{'op':'dispatch','event_id':'l1b','id':'l1b','seat':'seat-1','holder':'worker-9','at':33,'expires':50})
        self.assertEqual((d['decision'],d['lease_kind']),('dispatched','conditional'))
        # 条件执行权成功但缺受理凭证 -> 拒绝        self.assertEqual(budget.run(self.db,{'op':'complete','event_id':'noc','id':'noc','lease':'l1b','attempt':2,'holder':'worker-9','result':'success','at':34})['decision'],'credential_denied')
        # 新执行者用迟到的首份效果凭证完成 -> 认领首次生效结果
        cred=self.credential_l1()
        done=budget.run(self.db,{'op':'complete','event_id':'done2','id':'done2','lease':'l1b','attempt':2,'holder':'worker-9','result':'success','at':35,'credential':cred})
        self.assertEqual((done['decision'],done['result'],done['verdict']),('completed','claimed','applied'))
        self.assertEqual(one(self.db,"SELECT status FROM request_tickets WHERE id='t1'")['status'],'claimed')
        self.assertEqual(len(self.effect_rows()),1)
        self.assertTrue(replay(self.path)['verified'])
class ExclusiveRouteTests(WriteClaimBase):
    def test_retry_held_until_void_proof_then_claim_blocks_new_effect(self):
        self.inject_applied()
        queue.run(self.db,{'op':'grant','event_id':'g','ticket':'t1','mode':'exclusive','at':30})
        self.timeout31();self.late_success()
        # t=32: 逐次独占授权，无未生效可信证明 -> 仅查询/认领，不签新执行权
        self.assertEqual(queue.run(self.db,{'op':'retry','event_id':'r32','ticket':'t1','at':32})['decision'],'retry_held')
        q=queue.run(self.db,{'op':'query','event_id':'q','ticket':'t1'})
        self.assertEqual((q['status'],q['grant'],q['evidence']),('timed_out','exclusive',None))
        # t=33: 肯定生效凭证 -> 认领，仍不能取得新执行权
        cred=self.credential_l1()
        self.assertEqual(budget.run(self.db,{'op':'confirm_credential','event_id':'cc','credential':cred,'at':33})['decision'],'evidence_claimed')
        self.assertEqual(queue.run(self.db,{'op':'retry','event_id':'r33','ticket':'t1','at':33})['decision'],'retry_denied')
        self.assertEqual(one(self.db,"SELECT status FROM request_tickets WHERE id='t1'")['status'],'claimed')
        self.assertEqual(len(self.effect_rows()),1)
        self.assertTrue(replay(self.path)['verified'])
    def test_void_proof_unlocks_firm_lease_and_old_lease_cannot_write(self):
        self.inject_void()
        queue.run(self.db,{'op':'grant','event_id':'g','ticket':'t1','mode':'exclusive','at':30})
        self.timeout31();self.late_success()
        self.assertEqual(queue.run(self.db,{'op':'retry','event_id':'r32','ticket':'t1','at':32})['decision'],'retry_held')
        cred=self.credential_l1()
        self.assertEqual(budget.run(self.db,{'op':'confirm_credential','event_id':'cc','credential':cred,'at':33})['decision'],'evidence_noted')
        # 收到肯定未生效证明后才签新执行权（firm）
        r=queue.run(self.db,{'op':'retry','event_id':'r33','ticket':'t1','at':33})
        self.assertEqual((r['decision'],r['lease_kind']),('retry_queued','firm'))
        # 旧执行权对已重新派发的请求产生新效果 -> 拒绝
        self.assertEqual(acceptor.run(self.db,{'op':'submit_write','event_id':'oldw','lease':'l1','attempt':1,'holder':'worker-1','action':'write','body_hash':self.body_hash,'at':33})['decision'],'void_blocks_effect')
        d=queue.run(self.db,{'op':'dispatch','event_id':'l1b','id':'l1b','seat':'seat-1','holder':'worker-9','at':34,'expires':50})
        self.assertEqual((d['decision'],d['lease_kind']),('dispatched','firm'))
        w=acceptor.run(self.db,{'op':'submit_write','event_id':'neww','lease':'l1b','attempt':2,'holder':'worker-9','action':'write','body_hash':self.body_hash,'at':35})
        self.assertEqual(w['decision'],'effect_recorded')
        # 真正未执行的票重新取得处理权，且仍只有唯一业务效果
        rows=self.effect_rows();self.assertEqual([r['verdict'] for r in rows],['void','applied'])
        self.assertTrue(replay(self.path)['verified'])
class ControlAndSafetyTests(WriteClaimBase):
    def test_control_void_under_renewal_takes_firm_retry(self):
        # 对照：只把 t=29 受理结果改为明确未生效
        self.inject_void()
        queue.run(self.db,{'op':'grant','event_id':'g','ticket':'t1','mode':'renew','at':30})
        self.timeout31();self.late_success()
        r32=queue.run(self.db,{'op':'retry','event_id':'r32','ticket':'t1','at':32})
        self.assertEqual(r32['decision'],'retry_queued')
        cred=self.credential_l1()
        self.assertEqual(budget.run(self.db,{'op':'confirm_credential','event_id':'cc','credential':cred,'at':33})['decision'],'evidence_noted')
        # 证据落地后重新裁决：从条件升级为 firm 执行权
        self.assertEqual(queue.run(self.db,{'op':'retry','event_id':'r33','ticket':'t1','at':33})['decision'],'retry_denied')
        d=queue.run(self.db,{'op':'dispatch','event_id':'l1b','id':'l1b','seat':'seat-1','holder':'worker-9','at':34,'expires':50})
        self.assertEqual(d['lease_kind'],'firm')
    def test_t32_decisions_differ_and_t33_same_unique_effect(self):
        outcomes={}
        for mode in ('renew','exclusive'):
            tmp=tempfile.TemporaryDirectory();path=Path(tmp.name)/'claim.sqlite';db=connect(path)
            fixture(db,'priority_normal.json','priority');fixture(db,'queue_normal.json','queue')
            bh=one(db,"SELECT body_hash FROM request_tickets WHERE id='t1'")['body_hash']
            acceptor.run(db,{'op':'inject_effect','event_id':'e29','ticket':'t1','action':'write','body_hash':bh,'lease':'l1','attempt':1,'holder':'worker-1','at':29})
            queue.run(db,{'op':'grant','event_id':'g','ticket':'t1','mode':mode,'at':30})
            budget.run(db,{'op':'timeout','event_id':'to31','lease':'l1','at':31})
            outcomes[mode]=queue.run(db,{'op':'retry','event_id':'r32','ticket':'t1','at':32})['decision']
            ic=acceptor.run(db,{'op':'issue_credential','event_id':'ic','ticket':'t1','lease':'l1','attempt':1,'at':33})
            budget.run(db,{'op':'confirm_credential','event_id':'cc','credential':ic['credential'],'at':33})
            rows=many(db,"SELECT * FROM acceptance_effects WHERE write_id=?",(acceptor.write_id('t1','write',bh),))
            self.assertEqual(len(rows),1);self.assertEqual(rows[0]['verdict'],'applied')
            self.assertEqual(one(db,"SELECT status FROM request_tickets WHERE id='t1'")['status'],'claimed')
            self.assertTrue(replay(path)['verified'])
            db.close();tmp.cleanup()
        self.assertEqual(outcomes,{'renew':'retry_queued','exclusive':'retry_held'})
    def test_timeout_releases_seat_to_unrelated_request_while_evidence_pending(self):
        self.inject_applied()
        queue.run(self.db,{'op':'grant','event_id':'g','ticket':'t1','mode':'exclusive','at':30})
        self.timeout31()
        # 原票仍等待可认领证据，席位已可交给无关请求
        queue.run(self.db,{'op':'submit','event_id':'t3','id':'t3','tenant':'b','action':'write','body':{'item':9},'deadline':80,'at':31})
        d=queue.run(self.db,{'op':'dispatch','event_id':'lx','id':'lx','seat':'seat-1','holder':'w-x','at':31,'expires':45})
        self.assertEqual((d['decision'],d['ticket']),('dispatched','t3'))
        self.assertEqual(one(self.db,"SELECT status FROM request_tickets WHERE id='t1'")['status'],'timed_out')
        # 证据迟到仍可被认领
        cred=self.credential_l1()
        self.assertEqual(budget.run(self.db,{'op':'confirm_credential','event_id':'cc','credential':cred,'at':33})['decision'],'evidence_claimed')
    def test_near_simultaneous_old_credential_and_new_attempt_converge(self):
        for credential_first in (True,False):
            tmp=tempfile.TemporaryDirectory();path=Path(tmp.name)/'claim.sqlite';db=connect(path)
            fixture(db,'priority_normal.json','priority');fixture(db,'queue_normal.json','queue')
            bh=one(db,"SELECT body_hash FROM request_tickets WHERE id='t1'")['body_hash']
            acceptor.run(db,{'op':'inject_effect','event_id':'e29','ticket':'t1','action':'write','body_hash':bh,'lease':'l1','attempt':1,'holder':'worker-1','at':29})
            queue.run(db,{'op':'grant','event_id':'g','ticket':'t1','mode':'renew','at':30})
            budget.run(db,{'op':'timeout','event_id':'to31','lease':'l1','at':31})
            queue.run(db,{'op':'retry','event_id':'r32','ticket':'t1','at':32})
            d=queue.run(db,{'op':'dispatch','event_id':'l1b','id':'l1b','seat':'seat-1','holder':'worker-9','at':33,'expires':50})
            self.assertEqual(d['lease_kind'],'conditional')
            ic=acceptor.run(db,{'op':'issue_credential','event_id':'ic','ticket':'t1','lease':'l1','attempt':1,'at':33});cred=ic['credential']
            if credential_first:
                self.assertEqual(budget.run(db,{'op':'confirm_credential','event_id':'cc','credential':cred,'at':33})['decision'],'evidence_claimed')
                # 新尝试随后到达：票据已被首份效果认领，完成被拒且不产生第二份效果
                self.assertEqual(budget.run(db,{'op':'complete','event_id':'done2','id':'done2','lease':'l1b','attempt':2,'holder':'worker-9','result':'success','at':33,'credential':cred})['decision'],'evidence_conflict')
                self.assertEqual(one(db,"SELECT status FROM dispatch_leases WHERE id='l1b'")['status'],'active')
            else:
                done=budget.run(db,{'op':'complete','event_id':'done2','id':'done2','lease':'l1b','attempt':2,'holder':'worker-9','result':'success','at':33,'credential':cred})
                self.assertEqual(done['decision'],'completed')
                # 同一凭证再直接确认 -> 幂等，不产生第二份效果
                self.assertEqual(budget.run(db,{'op':'confirm_credential','event_id':'cc','credential':cred,'at':33})['decision'],'evidence_duplicate')
            rows=many(db,"SELECT * FROM acceptance_effects WHERE write_id=?",(acceptor.write_id('t1','write',bh),))
            self.assertEqual(len(rows),1)
            self.assertEqual(one(db,"SELECT status FROM request_tickets WHERE id='t1'")['status'],'claimed')
            self.assertEqual(len(many(db,"SELECT * FROM evidence_claims WHERE ticket='t1'")),1)
            self.assertTrue(replay(path)['verified'])
            db.close();tmp.cleanup()
    def test_borrow_returned_once_across_reload_and_replay(self):
        # 借用场景：超时归还必须恰好一次，退出重载后仍一致
        budget.run(self.db,{'op':'complete','event_id':'done-l2','id':'done-l2','lease':'l2','attempt':1,'holder':'worker-2','result':'success','at':12})
        budget.run(self.db,{'op':'pool','event_id':'pool-b','id':'pool-b','donor':'b','capacity':1,'start':12,'expires':70})
        # 缩小 a 份额，使 t1 超时后的重试派发必须借用 pool-b
        priority.run(self.db,{'op':'contract','event_id':'shrink-a','tenant':'a','generation':2,'share':0,'priority':1,'expires':100,'at':13,'approver':'platform'})
        self.inject_applied()
        queue.run(self.db,{'op':'grant','event_id':'g','ticket':'t1','mode':'renew','at':30})
        # 超时归还 l1（无借用）一次，票进入 timed_out
        self.assertEqual(self.timeout31()['decision'],'timed_out')
        self.assertEqual(one(self.db,"SELECT available FROM burst_pools WHERE id='pool-b'")['available'],1)
        queue.run(self.db,{'op':'retry','event_id':'r32','ticket':'t1','at':32})
        d=queue.run(self.db,{'op':'dispatch','event_id':'l1b','id':'l1b','seat':'seat-1','holder':'worker-9','at':33,'expires':50,'pool':'pool-b'})
        self.assertEqual(d['borrow'],'l1b-borrow')
        self.assertEqual(one(self.db,"SELECT available FROM burst_pools WHERE id='pool-b'")['available'],0)
        # 条件执行权带着首份效果凭证完成，借用归还一次
        cred=self.credential_l1()
        budget.run(self.db,{'op':'complete','event_id':'done2','id':'done2','lease':'l1b','attempt':2,'holder':'worker-9','result':'success','at':35,'credential':cred})
        self.assertEqual(one(self.db,"SELECT state FROM borrow_ledger WHERE id='l1b-borrow'")['state'],'returned')
        self.assertEqual(one(self.db,"SELECT available FROM burst_pools WHERE id='pool-b'")['available'],1)
        # 任何迟到消息都不触发第二次归还
        self.assertEqual(self.timeout31('to31b')['decision'],'not_timed_out')
        self.assertEqual(self.late_success('late31b')['decision'],'receipt_denied')
        self.assertEqual(budget.run(self.db,{'op':'confirm_credential','event_id':'cc2','credential':cred,'at':36})['decision'],'evidence_duplicate')
        self.assertEqual(one(self.db,"SELECT available FROM burst_pools WHERE id='pool-b'")['available'],1)
        # 退出后重载：状态与事件重放完全一致，借额仍只归还一次
        fresh=connect(self.path)
        self.assertEqual(one(fresh,"SELECT state FROM borrow_ledger WHERE id='l1b-borrow'")['state'],'returned')
        self.assertEqual(one(fresh,"SELECT available FROM burst_pools WHERE id='pool-b'")['available'],1)
        fresh.close()
        self.assertTrue(replay(self.path)['verified'])
    def test_acceptor_enforces_single_effect_and_evidence_conflicts(self):
        self.assertEqual(self.inject_applied()['decision'],'effect_recorded')
        # 同一写入身份第二次注入（任何租约）都不能再产生效果
        again=acceptor.run(self.db,{'op':'inject_effect','event_id':'e29b','ticket':'t1','action':'write','body_hash':self.body_hash,'lease':'l1','attempt':1,'holder':'worker-1','at':30})
        self.assertEqual(again['decision'],'duplicate_effect')
        # void 与 applied 互斥
        self.assertEqual(self.inject_void()['decision'],'effect_identity_conflict')
        # 伪造凭证（封印不匹配）与跨票凭证均被拒
        cred=self.credential_l1();forged=dict(cred,verdict='void')
        self.assertEqual(budget.run(self.db,{'op':'confirm_credential','event_id':'bad1','credential':forged,'at':33})['decision'],'credential_denied')
        other=dict(cred,ticket='t2',seal=acceptor.seal({k:v for k,v in cred.items() if k!='seal' and k!='ticket'} | {'ticket':'t2'}))
        self.assertEqual(budget.run(self.db,{'op':'confirm_credential','event_id':'bad2','credential':other,'at':33})['decision'],'credential_denied')
    def test_grant_conflicts_and_duplicates(self):
        self.assertEqual(queue.run(self.db,{'op':'grant','event_id':'g1','ticket':'t1','mode':'renew','at':30})['decision'],'grant_active')
        self.assertEqual(queue.run(self.db,{'op':'grant','event_id':'g2','ticket':'t1','mode':'renew','at':30})['decision'],'grant_duplicate')
        self.assertEqual(queue.run(self.db,{'op':'grant','event_id':'g3','ticket':'t1','mode':'exclusive','at':30})['decision'],'grant_conflict')
        self.assertEqual(queue.run(self.db,{'op':'grant','event_id':'g4','ticket':'t1','mode':'weird','at':30})['decision'],'grant_denied')
    def test_firm_lease_cannot_emit_two_applied_effects(self):
        # void 证明后取得 firm 新执行权：同一租约轮次的第二次写入必须被拒
        self.inject_void()
        queue.run(self.db,{'op':'grant','event_id':'g','ticket':'t1','mode':'exclusive','at':30})
        self.timeout31()
        cred=self.credential_l1()
        budget.run(self.db,{'op':'confirm_credential','event_id':'cc','credential':cred,'at':33})
        queue.run(self.db,{'op':'retry','event_id':'r33','ticket':'t1','at':33})
        d=queue.run(self.db,{'op':'dispatch','event_id':'l1b','id':'l1b','seat':'seat-1','holder':'worker-9','at':34,'expires':50})
        self.assertEqual(d['lease_kind'],'firm')
        first=acceptor.run(self.db,{'op':'submit_write','event_id':'w1','lease':'l1b','attempt':2,'holder':'worker-9','action':'write','body_hash':self.body_hash,'at':35})
        self.assertEqual(first['decision'],'effect_recorded')
        second=acceptor.run(self.db,{'op':'submit_write','event_id':'w2','lease':'l1b','attempt':2,'holder':'worker-9','action':'write','body_hash':self.body_hash,'at':36})
        self.assertEqual(second['decision'],'duplicate_effect')
        wid=acceptor.write_id('t1','write',self.body_hash)
        self.assertEqual(len(many(self.db,"SELECT * FROM acceptance_effects WHERE write_id=? AND verdict='applied'",(wid,))),1)
        self.assertTrue(replay(self.path)['verified'])
class FixtureReplayTests(unittest.TestCase):
    def build(self,name):
        tmp=tempfile.TemporaryDirectory();path=Path(tmp.name)/'claim.sqlite';db=connect(path)
        fixture(db,'priority_normal.json','priority');fixture(db,'queue_normal.json','queue')
        outcomes=fixture(db,name,'acceptor')
        return tmp,path,db,outcomes
    def test_renewal_fixture_replays_conditional_lease_and_credential(self):
        tmp,path,db,outcomes=self.build('acceptor_claim_renew.json')
        self.assertEqual([o['decision'] for o in outcomes],['effect_recorded','grant_active','timed_out','receipt_denied','retry_queued','dispatched','duplicate_effect','credential_issued'])
        self.assertEqual(one(db,"SELECT lease_kind FROM dispatch_leases WHERE id='l1b'")['lease_kind'],'conditional')
        cred=outcomes[-1]['credential']
        self.assertEqual(budget.run(db,{'op':'confirm_credential','event_id':'cc','credential':cred,'at':34})['decision'],'evidence_claimed')
        self.assertTrue(replay(path)['verified']);db.close();tmp.cleanup()
    def test_exclusive_fixture_holds_then_claims(self):
        tmp,path,db,outcomes=self.build('acceptor_claim_exclusive.json')
        self.assertEqual([o['decision'] for o in outcomes],['effect_recorded','grant_active','timed_out','receipt_denied','retry_held','ticket_state','credential_issued'])
        cred=outcomes[-1]['credential']
        self.assertEqual(budget.run(db,{'op':'confirm_credential','event_id':'cc','credential':cred,'at':33})['decision'],'evidence_claimed')
        self.assertEqual(one(db,"SELECT status FROM request_tickets WHERE id='t1'")['status'],'claimed')
        self.assertTrue(replay(path)['verified']);db.close();tmp.cleanup()
    def test_void_control_fixture_regrants_firm_lease(self):
        tmp,path,db,outcomes=self.build('acceptor_claim_void.json')
        self.assertEqual([o['decision'] for o in outcomes],['void_recorded','grant_active','timed_out','retry_held','credential_issued'])
        cred=outcomes[-1]['credential']
        self.assertEqual(budget.run(db,{'op':'confirm_credential','event_id':'cc','credential':cred,'at':33})['decision'],'evidence_noted')
        r=queue.run(db,{'op':'retry','event_id':'fx-r33','ticket':'t1','at':33})
        self.assertEqual((r['decision'],r['lease_kind']),('retry_queued','firm'))
        d=queue.run(db,{'op':'dispatch','event_id':'fx-l1b','id':'l1b','seat':'seat-1','holder':'worker-9','at':34,'expires':50})
        self.assertEqual((d['decision'],d['lease_kind']),('dispatched','firm'))
        bh=one(db,"SELECT body_hash FROM request_tickets WHERE id='t1'")['body_hash']
        self.assertEqual(acceptor.run(db,{'op':'submit_write','event_id':'fx-new-write','lease':'l1b','attempt':2,'holder':'worker-9','action':'write','body_hash':bh,'at':35})['decision'],'effect_recorded')
        self.assertEqual(acceptor.run(db,{'op':'submit_write','event_id':'fx-old-write','lease':'l1','attempt':1,'holder':'worker-1','action':'write','body_hash':bh,'at':35})['decision'],'void_blocks_effect')
        wid=acceptor.write_id('t1','write',bh)
        self.assertEqual([r['verdict'] for r in many(db,'SELECT verdict FROM acceptance_effects WHERE write_id=? ORDER BY rowid',(wid,))],['void','applied'])
        self.assertTrue(replay(path)['verified']);db.close();tmp.cleanup()
if __name__=='__main__':unittest.main()
