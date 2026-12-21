"""Offline regression tests; Telegram transport is mocked, SQLite is real."""
import asyncio
import copy
import os
import sys
import time
import types
import unittest
from unittest.mock import AsyncMock, patch
os.environ['MAFIA_DB'] = ':memory:'
try:
    import telegram
    import dotenv
except ImportError:
    for name in ('telegram', 'telegram.constants', 'telegram.ext', 'dotenv'):
        sys.modules[name] = types.ModuleType(name)
    class Button:
        def __init__(self, text, **kw): self.text = text; self.__dict__.update(kw)
    class Markup:
        def __init__(self, rows): self.inline_keyboard = rows
    t = sys.modules['telegram']; t.InlineKeyboardButton = Button; t.InlineKeyboardMarkup = Markup
    for name in ('InlineQueryResultArticle', 'InputTextMessageContent', 'Update'):
        setattr(t, name, object)
    sys.modules['telegram.constants'].ChatType = object
    for name in ('Application','CallbackQueryHandler','ChosenInlineResultHandler','CommandHandler','ContextTypes','InlineQueryHandler'):
        setattr(sys.modules['telegram.ext'], name, object)
    sys.modules['dotenv'].load_dotenv = lambda: None
import mafia_bot as m
m.store.conn.close()

class GameTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        m.store = m.Store(':memory:'); m.timer_tasks.clear()
        self.ctx = types.SimpleNamespace(bot=types.SimpleNamespace(edit_message_text=AsyncMock(), send_message=AsyncMock()))
    async def asyncTearDown(self):
        for t in m.timer_tasks.values(): t.cancel()
        await asyncio.gather(*m.timer_tasks.values(), return_exceptions=True)
        m.timer_tasks.clear(); m.store.conn.close()
    def game(self, phase='night'):
        return dict(id='test', creator_id=1, creator_name='أحمد', inline_message_id='shared', status='running', phase=phase, round=3, deadline=time.time()+30, players=[dict(id=i, name=n, role=r, alive=True) for i,(n,r) in enumerate(zip(['أحمد','خالد','محمد','علي','عمر','يوسف','حسن','زيد'], ['mafia','mafia','doctor','police','civilian','civilian','civilian','civilian']),1)], night_actions={'kill':[], 'protect':{}, 'investigate':{}}, day_votes=[])
    async def resolve(self,g):
        await m.store.save(g); await m.resolve_phase(self.ctx,g); return await m.store.get(g['id'])
    async def press(self,g,actor,target):
        q=types.SimpleNamespace(data=f"x|test|{target}|{g['round']}|{g['phase']}",from_user=types.SimpleNamespace(id=actor),inline_message_id='shared',answer=AsyncMock())
        await m.callback(types.SimpleNamespace(callback_query=q),self.ctx); return q
    async def test_exact_final_footer_for_both_teams(self):
        for winner in ('فريق المافيا', 'فريق المدنيين'):
            g = self.game()
            m.end_game(g, winner, '')
            text = m.final_results_text(g)
            self.assertEqual(text.splitlines()[-1], '⊰᯽⊱┈❊ مبروك للفريق الفائز ❊┈⊰᯽⊱')
            self.assertNotIn('تحدٍ جديد، حماس أكبر، ومتعة لا تنتهي!', text)

    async def test_decorated_bold_final_title_for_both_teams(self):
        for winner in ('فريق المافيا', 'فريق المدنيين'):
            g = self.game()
            m.end_game(g, winner, '')
            text = m.final_results_text(g)
            self.assertEqual(text.splitlines()[0], '<b>꧁༺ 🏁 انتهت لعبة المافيا 🏁 ༻꧂</b>')
            self.assertIn('أدوار الجميع', text)

    async def test_clean_result_headers_and_legacy_reason(self):
        g = self.game()
        for player in g['players'][4:]:
            player['alive'] = False
        self.assertTrue(m.check_winner(g))
        self.assertEqual(g['winner_text'], 'فريق المافيا')
        self.assertEqual(g['end_reason'], '')
        g['end_reason'] = 'أصبح عدد المافيا مساوياً لعدد بقية اللاعبين أو أكبر.'
        text = m.final_results_text(g)
        self.assertNotIn(g['end_reason'], text)
        self.assertIn('الفائزون (فريق المافيا) 🏆🥇', text)
        self.assertIn('الخاسرون (فريق المدنيين) :', text)
        self.assertNotIn('( الفائز )', text)
        self.assertNotIn('(2)', text)
        self.assertNotIn('(6)', text)
        self.assertIn('أدوار الجميع', text)
        self.assertIn('<blockquote', text)
        m.end_game(g, 'فريق المدنيين', 'تم التخلص من جميع أفراد المافيا.')
        self.assertIn(g['end_reason'], m.final_results_text(g))

    async def test_select_limit_creator_only_and_persist(self):
        async def choose(actor, limit):
            q=types.SimpleNamespace(data=f'limit|test|{limit}',from_user=types.SimpleNamespace(id=actor),inline_message_id='shared',answer=AsyncMock())
            await m.callback(types.SimpleNamespace(callback_query=q),self.ctx)
            return q
        for limit in (15,20,25):
            g=self.game(); g.update(status='open', phase=None); await m.store.save(g)
            await choose(2,25); self.assertEqual(m.player_limit(await m.store.get('test')),20)
            await choose(1,30)
            saved=await m.store.get('test')
            self.assertFalse(saved.get('player_limit_locked',False))
            self.assertEqual(len(m.keyboard_for(saved).inline_keyboard[1]),3)
            await choose(1,limit); saved=await m.store.get('test')
            self.assertEqual(m.player_limit(saved),limit)
            self.assertTrue(saved['player_limit_locked'])
            self.assertIn(f'8/{limit}',m.game_text(saved))
            rows=m.keyboard_for(saved).inline_keyboard
            self.assertEqual(len(rows),2)
            self.assertEqual([b.callback_data for row in rows for b in row],['j|test','b|test'])
            published=self.ctx.bot.edit_message_text.call_args.kwargs['reply_markup']
            self.assertEqual(len(published.inline_keyboard),2)
            q=await choose(1,25 if limit!=25 else 15)
            self.assertIn('تثبيت',q.answer.call_args.args[0])
            self.assertEqual(m.player_limit(await m.store.get('test')),limit)
        saved['status']='running'; await m.store.save(saved); await choose(1,15)
        self.assertEqual(m.player_limit(await m.store.get('test')),25)

    async def test_limit_too_small_does_not_lock(self):
        g=self.game(); g.update(status='open',phase=None,players=[dict(id=i,name=str(i),alive=True) for i in range(1,17)])
        await m.store.save(g)
        q=types.SimpleNamespace(data='limit|test|15',from_user=types.SimpleNamespace(id=1),inline_message_id='shared',answer=AsyncMock())
        await m.callback(types.SimpleNamespace(callback_query=q),self.ctx)
        saved=await m.store.get('test')
        self.assertFalse(saved.get('player_limit_locked',False))
        self.assertEqual(len(m.keyboard_for(saved).inline_keyboard),3)

    async def test_join_limit_25(self):
        g=self.game(); g.update(status='open',phase=None,player_limit=25,players=[dict(id=i,name=str(i),alive=True) for i in range(1,25)])
        await m.store.save(g)
        for uid in (25,26):
            q=types.SimpleNamespace(data='j|test',from_user=types.SimpleNamespace(id=uid,first_name=str(uid),last_name=None,username=None),inline_message_id='shared',answer=AsyncMock())
            await m.callback(types.SimpleNamespace(callback_query=q),self.ctx)
        self.assertEqual(len((await m.store.get('test'))['players']),25)
        self.assertIn('اكتمل',q.answer.call_args.args[0])
    async def test_two_police_independent_investigations(self):
        g=self.game(); g['players'][5]['role']='police'; await m.store.save(g)
        for actor,target in ((4,1),(6,3)):
            q=await self.press(g,actor,target); self.assertIn('الدور الحقيقي',q.answer.call_args.args[0]); self.assertTrue(q.answer.call_args.kwargs['show_alert'])
            q=await self.press(g,actor,5); self.assertIn('بالفعل',q.answer.call_args.args[0])
        saved=await m.store.get('test'); self.assertEqual(saved['night_actions']['investigate'],{'4':[1],'6':[3]})
        saved['players'][3]['alive']=False; saved['night_actions']['investigate']={}; await m.store.save(saved)
        q=await self.press(g,4,1); self.assertIn('خرجت',q.answer.call_args.args[0])
        q=await self.press(g,6,1); self.assertIn('مافيا',q.answer.call_args.args[0])
    async def test_police_chances_by_initial_player_count(self):
        for n in (5, 15, 16, 20, 25):
            g = self.game()
            g['round'] = 1
            g['players'] = [dict(id=i, name=str(i), role='police' if i==4 else 'mafia' if i==1 else 'civilian', alive=True) for i in range(1,n+1)]
            if n > 15:
                for p in g['players'][15:]:
                    p['alive'] = False
            await m.store.save(g)
            for round_no in range(1,7):
                g = await m.store.get('test')
                self.assertEqual(g['round'], round_no)
                self.assertEqual(g['night_actions']['investigate'], {})
                limit = 2 if n > 15 and round_no % 2 == 0 else 1
                q = await self.press(g,4,4); self.assertIn('نفسك',q.answer.call_args.args[0])
                q = await self.press(g,4,1); self.assertIn('مافيا',q.answer.call_args.args[0]); self.assertTrue(q.answer.call_args.kwargs['show_alert'])
                self.assertIn(f'الفرص المتبقية: {limit-1}',q.answer.call_args.args[0])
                q = await self.press(g,4,1); self.assertIn('بالفعل',q.answer.call_args.args[0])
                q = await self.press(g,4,2)
                self.assertIn('الدور الحقيقي' if limit==2 else 'بالفعل',q.answer.call_args.args[0])
                q = await self.press(g,4,3); self.assertIn('بالفعل',q.answer.call_args.args[0])
                saved = await m.store.get('test')
                self.assertEqual(saved['night_actions']['investigate']['4'], [1,2] if limit==2 else [1])
                saved['phase']='day'; await m.store.save(saved)
                await m.resolve_phase(self.ctx,saved)

    async def test_police_unused_chances_do_not_accumulate(self):
        g=self.game(); g['round']=2
        g['players'].extend(dict(id=i,name=str(i),role='civilian',alive=True) for i in range(9,17))
        await m.store.save(g)
        q=await self.press(g,4,1); self.assertIn('الفرص المتبقية: 1',q.answer.call_args.args[0])
        saved=await m.store.get('test'); saved['phase']='day'; await m.store.save(saved)
        await m.resolve_phase(self.ctx,saved)
        g=await m.store.get('test'); self.assertEqual(g['round'],3)
        q=await self.press(g,4,2); self.assertIn('الفرص المتبقية: 0',q.answer.call_args.args[0])
        q=await self.press(g,4,3); self.assertIn('بالفعل',q.answer.call_args.args[0])

    async def test_police_legacy_saved_investigation(self):
        g=self.game(); g['players'].extend(dict(id=i,name=str(i),role='civilian',alive=True) for i in range(9,17))
        g['round']=2; g['night_actions']['investigate']={'4':1}; await m.store.save(g)
        q=await self.press(g,4,1); self.assertIn('بالفعل',q.answer.call_args.args[0])
        q=await self.press(g,4,2); self.assertIn('الدور الحقيقي',q.answer.call_args.args[0])
        self.assertEqual((await m.store.get('test'))['night_actions']['investigate']['4'],[1,2])

    async def test_large_role_distribution_and_results_length(self):
        import html,re
        for n in range(5,26):
            g=self.game(); g['players']=[dict(id=i,name='😀'*60,alive=True) for i in range(n)]
            m.assign_roles(g); counts=m.role_counts(n)
            self.assertEqual(counts['police'],1)
            self.assertEqual(counts['mafia'],(n+4)//5)
            self.assertEqual(sum(counts.values()),n)
            self.assertEqual(sum(p['role']=='police' for p in g['players']),counts['police'])
            m.end_game(g,'فريق المدنيين',''); text=m.final_results_text(g)
            self.assertLessEqual(len(html.unescape(re.sub(r'<[^>]+>','',text)).encode('utf-16-le'))//2,4096)
            self.assertEqual(text.count('Player :'),2*n)
    async def test_start_button_and_reveal(self):
        for n in (5, 6, 10, 15, 16, 19, 20, 25):
            g=self.game(); g.update(status='open', phase=None, player_limit=25, players=[dict(id=i,name=f'Player {i}',alive=True) for i in range(1,n+1)])
            await m.store.save(g)
            q=types.SimpleNamespace(data='b|test',from_user=types.SimpleNamespace(id=1),inline_message_id='shared',answer=AsyncMock())
            await m.callback(types.SimpleNamespace(callback_query=q),self.ctx)
            out=await m.store.get('test'); self.assertEqual(out['phase'],'reveal'); self.assertEqual(len(out['players']),n)
            self.assertEqual(sum(p['role']=='police' for p in out['players']), 1)
            self.assertIn('بدء اللعبة',q.answer.call_args.args[0]); self.assertIn('إظهار دوري السري',m.keyboard_for(out).inline_keyboard[0][0].text)
            await m.resolve_phase(self.ctx,out); self.assertEqual((await m.store.get('test'))['phase'],'night')
    async def test_start_edit_failure_retry(self):
        g=self.game(); g.update(status='open',phase=None); await m.store.save(g)
        self.ctx.bot.edit_message_text.side_effect=RuntimeError('simulated edit failure')
        self.assertTrue(await m.begin_game(self.ctx,g))
        saved=await m.store.get('test'); self.assertTrue(saved['pending_publish']); self.assertIsNone(saved['deadline'])
        self.ctx.bot.edit_message_text.side_effect=None
        await m.schedule_phase(self.ctx,saved)
        out=await m.store.get('test'); self.assertEqual(out['phase'],'reveal'); self.assertEqual(out['players'],saved['players']); self.assertFalse(out['pending_publish'])
    async def test_timeout_retry_same_payload(self):
        from unittest.mock import patch
        g=self.game(); g.update(status='open',phase=None); await m.store.save(g)
        self.ctx.bot.edit_message_text.side_effect=[TimeoutError('timed out'), RuntimeError('Message is not modified')]
        with patch.object(m.asyncio,'sleep',new=AsyncMock()):
            self.assertTrue(await m.begin_game(self.ctx,g))
        calls=self.ctx.bot.edit_message_text.await_args_list
        self.assertEqual(len(calls),2)
        self.assertEqual(calls[0].kwargs['text'],calls[1].kwargs['text'])
        self.assertEqual(calls[0].kwargs['read_timeout'],20)
        self.assertEqual((await m.store.get('test'))['phase'],'reveal')
    async def test_start_expired_ack(self):
        g=self.game(); g.update(status='open',phase=None); await m.store.save(g)
        q=types.SimpleNamespace(data='b|test',from_user=types.SimpleNamespace(id=1),inline_message_id='shared',answer=AsyncMock(side_effect=RuntimeError('expired callback')))
        await m.callback(types.SimpleNamespace(callback_query=q),self.ctx)
        self.assertEqual((await m.store.get('test'))['phase'],'reveal')
    async def test_night_all_roles(self):
        for target,label,joke in [(2,'مافيا','انتهت مسيرة'),(3,'طبيب','انتهت المناوبة'),(4,'شرطي','تم اغتيال'),(5,'مدني','تم التضحيه')]:
            g=self.game(); await m.store.save(g); await self.press(g,1,target)
            old=await m.store.get('test'); out=await self.resolve(old)
            victim=m.player_by_id(out,target); self.assertFalse(victim['alive'])
            text=m.game_text(out); self.assertIn(f"🔪 المافيا قتلت 🔴 <b>{victim['name']}</b> وطلع {label}!",text); self.assertIn(joke,text)
            self.assertIn(victim['name']+' 💀',text); self.assertLess(text.index(joke),text.index('<blockquote'))
            self.assertNotIn('الدور الحقيقي',text); self.assertEqual(self.ctx.bot.edit_message_text.call_args.kwargs['inline_message_id'],'shared')
            count=self.ctx.bot.edit_message_text.await_count; await m.resolve_phase(self.ctx,old); self.assertEqual(count,self.ctx.bot.edit_message_text.await_count)
            self.assertEqual(self.ctx.bot.send_message.await_count,0)
    async def test_day_and_final(self):
        g=self.game('day'); g['players'][1]['alive']=False; g['day_votes']=[1,1,3]; out=await self.resolve(g)
        self.assertEqual(out['status'],'finished'); text=m.game_text(out)
        self.assertIn('⚖️ تم إعدام 🔴 <b>أحمد</b> وطلع مافيا!',text); self.assertIn('انتهت مسيرة أحمد',text); self.assertIn('أحمد 💀',text.replace(m._PDI,'')); self.assertIn('🏆🥇',text); self.assertNotIn('( الفائز )',text); self.assertNotIn('%',text); self.assertLess(text.index('تم إعدام'),text.index('❌ الخاسرون (فريق المافيا)'))
    async def test_final_results_rtl_mixed_names(self):
        g = self.game()
        g['players'][0].update(name='Alex <X> & Co', alive=False)
        g['players'][1]['name'] = 'محمد English\nName\u202e'
        g['players'][2]['name'] = '123'
        m.end_game(g, 'فريق المدنيين', '')
        text = m.final_results_text(g)
        import re
        blocks = re.findall(r'<blockquote(?: expandable)?>(.*?)</blockquote>', text, re.S)
        self.assertEqual(len(blocks), 3)
        self.assertEqual(text.count('<blockquote expandable>'), 2)
        rows = [row for block in blocks for row in block.splitlines()]
        self.assertEqual(len(rows), 2 * len(g['players']))
        self.assertIn(m._FSI + '123' + m._PDI, rows[0])
        self.assertIn(m._FSI + 'Alex &lt;X&gt; &amp; Co' + m._PDI, rows[6])
        self.assertIn(m._FSI + 'محمد English Name' + m._PDI, rows[7])
        self.assertTrue(all(row.startswith(m._RLM) and row.endswith(m._RLM) for row in rows))
        self.assertTrue(all('Player :' in row for row in rows))
        self.assertNotIn('\u202e', text)
        self.assertIn('الفائزون (فريق المدنيين) 🏆🥇', text)
        self.assertLess(text.index('الفائزون'), text.index('الخاسرون'))

    async def test_final_role_distribution_explicit_status(self):
        g = self.game()
        g['players'][0]['alive'] = False
        g['players'][2]['alive'] = False
        g['players'][4]['original_role'] = 'sniper'
        self.assertNotIn('أدوار الجميع', m.game_text(g))
        m.end_game(g, 'فريق المدنيين', '')
        text = m.game_text(g).replace(m._PDI, '')
        teams, roles = text.split('📋 أدوار الجميع', 1)
        self.assertEqual(teams.count('<blockquote'), 2)
        self.assertNotIn(' | ', teams)
        self.assertEqual(roles.count('<blockquote expandable>'), 1)
        self.assertEqual(roles.count(' | '), 2 * len(g['players']))
        for expected in ('أحمد 💀 | 🕵️ مافيا | قتيل', 'خالد 🟢 | 🕵️ مافيا | حي',
                         'محمد 💀 | 👨‍⚕️ طبيب | قتيل', 'علي 🟢 | 👮 شرطي | حي',
                         'عمر 🟢 | قناص 🎯 | حي', 'يوسف 🟢 | 👤 مدني | حي'):
            self.assertIn(expected, text)
        self.assertEqual(text.count('<blockquote'), 3)
        self.assertEqual(text.count(m._FSI), 2 * len(g['players']))
        self.assertEqual(m.keyboard_for(g).inline_keyboard[0][0].url, m.BOT_CHANNEL_URL)

    async def test_individual_mafia_repeated_votes_beat_teammate(self):
        g = self.game(); await m.store.save(g)
        for _ in range(7): await self.press(g, 1, 5)
        for _ in range(3): await self.press(g, 2, 6)
        saved = await m.store.get('test')
        self.assertEqual(saved['night_actions']['kill'], [5]*7 + [6]*3)
        out = await self.resolve(saved)
        self.assertFalse(m.player_by_id(out, 5)['alive'])
        self.assertTrue(m.player_by_id(out, 6)['alive'])

    async def test_individual_mafia_no_consensus_required(self):
        g = self.game(); await m.store.save(g)
        await self.press(g, 1, 5)
        out = await self.resolve(await m.store.get('test'))
        self.assertFalse(m.player_by_id(out, 5)['alive'])

    async def test_individual_mafia_tie_and_self_vote(self):
        g = self.game(); await m.store.save(g)
        await self.press(g, 1, 1)
        await self.press(g, 1, 5); await self.press(g, 2, 6)
        saved = await m.store.get('test')
        self.assertEqual(saved['night_actions']['kill'], [5, 6])
        with patch.object(m.secrets, 'choice', return_value=6) as choose:
            out = await self.resolve(saved)
        choose.assert_called_once_with([5, 6])
        self.assertFalse(m.player_by_id(out, 6)['alive'])
        self.assertTrue(m.player_by_id(out, 5)['alive'])
        self.assertIn('المافيا قتلت', out['last_event'])
        for word in ('تعادل', 'عشوائي'):
            self.assertNotIn(word, m.game_text(out))

    async def test_night_tie_excludes_mafia_and_lower_votes(self):
        g = self.game(); g['night_actions']['kill'] = [1,1,3,3,5,5,6]
        with patch.object(m.secrets, 'choice', return_value=3) as choose:
            out = await self.resolve(g)
        choose.assert_called_once_with([3,5])
        self.assertFalse(m.player_by_id(out,3)['alive'])
        self.assertTrue(all(p['alive'] for p in out['players'] if p['id'] != 3))

    async def test_night_tie_only_mafia_no_victim(self):
        g = self.game(); g['night_actions']['kill'] = [1,2,1,2,5]
        with patch.object(m.secrets, 'choice') as choose:
            out = await self.resolve(g)
        choose.assert_not_called()
        self.assertTrue(all(p['alive'] for p in out['players']))

    async def test_night_tie_doctor_protects_selected_victim(self):
        g = self.game(); g['night_actions'].update(kill=[3,4], protect={'3':4})
        with patch.object(m.secrets, 'choice', return_value=4) as choose:
            out = await self.resolve(g)
        choose.assert_called_once_with([3,4])
        self.assertTrue(all(p['alive'] for p in out['players']))
        self.assertIn('المافيا حاولت قتل الضحية، لكن الطبيب عالجها',out['last_event'])
        self.assertNotIn('عشوائي',out['last_event'])

    async def test_doctor_rescue_announcement_for_each_role(self):
        for target in (3, 4, 5, 6):
            g = self.game()
            if target == 6:
                g['players'][5]['role'] = 'sniper'
            g['players'][target-1]['name'] = 'A <&>'
            g['night_actions'].update(kill=[target], protect={'3':target})
            out = await self.resolve(g)
            self.assertTrue(m.player_by_id(out,target)['alive'])
            self.assertEqual(out['last_event'], '🔪 المافيا حاولت قتل الضحية، لكن الطبيب عالجها! 🩺❤️')
            self.assertEqual(out['last_event_html'], out['last_event'])
            self.assertNotIn('A &lt;&amp;&gt;', out['last_event_html'])
            self.assertIn(out['last_event'], m.game_text(out))
            self.assertNotIn('وطلع',out['last_event'])

    async def test_rescue_not_announced_without_matching_attack(self):
        for votes in ([], [5]):
            g = self.game()
            g['night_actions'].update(kill=votes, protect={'3':4})
            out = await self.resolve(g)
            self.assertNotIn('الطبيب عالجها',out['last_event'])
            self.assertTrue(m.player_by_id(out,4)['alive'])
            self.assertEqual(m.player_by_id(out,5)['alive'], not bool(votes))

    async def test_protection_tie_no_votes(self):
        for votes,protect in [([3],{'3':3}),([],{})]:
            g=self.game(); g['night_actions']['kill']=votes; g['night_actions']['protect']=protect; out=await self.resolve(g)
            self.assertTrue(all(p['alive'] for p in out['players'])); self.assertNotIn('قتلت',out['last_event'])
        g=self.game('day'); g['day_votes']=[1,2]; out=await self.resolve(g); self.assertIn('تعادل',out['last_event'])
    async def test_civilian_private_message(self):
        for phase in ('reveal', 'night', 'day'):
            g = self.game(phase)
            await m.store.save(g)
            q = types.SimpleNamespace(data='r|test', from_user=types.SimpleNamespace(id=5), inline_message_id='shared', answer=AsyncMock())
            await m.callback(types.SimpleNamespace(callback_query=q), self.ctx)
            q.answer.assert_awaited_once_with('دورك مدني\n\nاحتفظ بالسر المافيا لا يمردغوك', show_alert=True)

    async def test_police_private_message(self):
        for phase in ('reveal', 'night', 'day'):
            g = self.game(phase)
            await m.store.save(g)
            q = types.SimpleNamespace(data='r|test', from_user=types.SimpleNamespace(id=4), inline_message_id='shared', answer=AsyncMock())
            await m.callback(types.SimpleNamespace(callback_query=q), self.ctx)
            q.answer.assert_awaited_once_with('انت الشرطي\n\nمهمتك التحقيق مع الاعضاء للتأكد إذا كان مافيا أم لا', show_alert=True)

    async def test_reveal_police_and_votes(self):
        g=self.game('reveal'); out=await self.resolve(g); self.assertEqual(out['phase'],'night')
        q=await self.press(out,4,3); self.assertIn('طبيب',q.answer.call_args.args[0]); self.assertTrue(q.answer.call_args.kwargs['show_alert'])
        q=await self.press(out,4,5); self.assertIn('بالفعل',q.answer.call_args.args[0]); self.assertNotIn('طبيب',m.game_text(await m.store.get('test')))
        g=self.game('day'); await m.store.save(g); await self.press(g,3,1); await self.press(g,3,1); self.assertEqual((await m.store.get('test'))['day_votes'],[1,1])
    async def test_distribution_and_mafia_win(self):
        for n in range(5,21):
            c=m.role_counts(n); self.assertEqual(c['mafia'],1 if n==5 else 2 if n<=10 else 3 if n<=15 else 4); self.assertEqual(sum(c.values()),n)
        g=self.game(); g['players'][4]['alive']=g['players'][5]['alive']=g['players'][6]['alive']=False; g['night_actions']['kill']=[3]; out=await self.resolve(g)
        self.assertEqual(out['winner_text'],'فريق المافيا'); self.assertIn('الفائزون (فريق المافيا) 🏆🥇',m.game_text(out))
    async def test_escaping_and_buttons(self):
        g=self.game(); g['players'][2]['name']='<أحمد &>'; g['night_actions']['kill']=[3]; out=await self.resolve(g); text=m.game_text(out)
        self.assertIn('&lt;أحمد &amp;&gt; 💀',text); self.assertNotIn('<أحمد &>',text)
        buttons=m.keyboard_for(out).inline_keyboard; self.assertIn('إظهار دوري السري',buttons[-1][0].text); self.assertEqual(len(buttons),8)

class SniperTests(GameTests):
    def sniper_game(self):
        g=self.game(); g['round']=1
        g['players'][4].update(role='sniper', original_role='sniper', sniper_used=False, sniper_nights=0)
        return g
    async def test_sniper_distribution(self):
        for n in range(5,21):
            g=self.sniper_game(); g['players']=[dict(id=i,name=str(i)) for i in range(n)]
            m.assign_roles(g)
            self.assertEqual(sum(p['role']=='sniper' for p in g['players']),1)
            self.assertEqual(len(g['players']),n)
    async def test_sniper_success_and_display(self):
        g=self.sniper_game(); g['night_actions']['protect']={'3':1}
        await m.store.save(g); await self.press(g,5,1)
        q=await self.press(g,5,2); self.assertIn('بالفعل',q.answer.call_args.args[0])
        out=await self.resolve(await m.store.get('test')); p=m.player_by_id(out,5)
        self.assertTrue(p['alive']); self.assertTrue(p['sniper_used']); self.assertEqual(p['role'],'civilian'); self.assertEqual(m.display_role(p),'sniper')
        self.assertFalse(m.player_by_id(out,1)['alive']); self.assertIn('القناص قتل',out['last_event']); self.assertNotIn('عمر',out['last_event'])
        out['phase']='night'; out['round']=2; out['deadline']=time.time()+30; out['night_actions']={'kill':[],'protect':{},'investigate':{}}
        await m.store.save(out); q=await self.press(out,4,5); self.assertIn('قناص 🎯',q.answer.call_args.args[0]); q=await self.press(out,5,2); self.assertIn('ليس لديك',q.answer.call_args.args[0])
        q=types.SimpleNamespace(data='r|test',from_user=types.SimpleNamespace(id=5),inline_message_id='shared',answer=AsyncMock())
        await m.callback(types.SimpleNamespace(callback_query=q),self.ctx); self.assertIn('استُخدمت رصاصتك',q.answer.call_args.args[0])
        m.end_game(out,'فريق المدنيين',''); self.assertIn('عمر 🟢 | قناص 🎯 | حي',m.final_results_text(out).replace(m._PDI,''))
    async def test_sniper_wrong_targets(self):
        for target in (3,4,6):
            g=self.sniper_game(); g['night_actions']['sniper']={'5':target}; g['night_actions']['protect']={'3':5}
            out=await self.resolve(g); self.assertFalse(m.player_by_id(out,5)['alive']); self.assertTrue(m.player_by_id(out,target)['alive']); self.assertIn('💥 تم قتل القناص',out['last_event'])
    async def test_sniper_expiration_and_stale_timer(self):
        g=self.sniper_game()
        for n in (1,2,3):
            g['round']=n; g['phase']='night'; g['deadline']=time.time()+30; g['night_actions']={'kill':[],'protect':{},'investigate':{}}
            old=copy.deepcopy(g); g=await self.resolve(g); await m.resolve_phase(self.ctx,old)
            self.assertEqual(m.player_by_id(g,5)['sniper_nights'],n); self.assertEqual(m.player_by_id(g,5)['alive'],n<3)
        self.assertIn('⏰ لم يستخدم القناص',g['last_event'])
    async def test_sniper_killed_before_shot(self):
        g=self.sniper_game(); g['night_actions'].update(kill=[5],sniper={'5':1})
        out=await self.resolve(g); p=m.player_by_id(out,5)
        self.assertFalse(p['alive']); self.assertFalse(p['sniper_used']); self.assertEqual(p['sniper_nights'],0); self.assertTrue(m.player_by_id(out,1)['alive']); self.assertIn('طلع قناص 🎯',out['last_event'])
    async def test_sniper_day_execution_before_and_after(self):
        for converted in (False,True):
            g=self.sniper_game(); g['phase']='day'; g['day_votes']=[5,5]; g['players'][4].update(role='civilian' if converted else 'sniper',sniper_used=converted)
            out=await self.resolve(g); self.assertFalse(m.player_by_id(out,5)['alive']); self.assertIn('💔 تم قتل عمر وطلع قناص 🎯',out['last_event'])
    async def test_sniper_two_events_and_winner(self):
        g=self.sniper_game(); g['players'][1]['alive']=False; g['night_actions'].update(kill=[6],sniper={'5':1})
        out=await self.resolve(g); self.assertEqual(out['winner_text'],'فريق المدنيين'); self.assertIn('المافيا قتلت يوسف',out['last_event']); self.assertIn('القناص قتل أحمد',out['last_event']); self.assertIn('عمر 🟢 | قناص 🎯 | حي',m.game_text(out).replace(m._PDI,''))
    async def test_sniper_already_dead_target(self):
        g=self.sniper_game(); g['night_actions'].update(kill=[1],sniper={'5':1})
        out=await self.resolve(g); p=m.player_by_id(out,5); self.assertFalse(p['sniper_used']); self.assertEqual(p['sniper_nights'],1); self.assertTrue(p['alive'])

    async def test_highlight_all_deaths_and_escape(self):
        for role in ('mafia','police','doctor','civilian','sniper'):
            for phase in ('night','day'):
                p=dict(name='A<&>',role=role,alive=True)
                g=self.game(); m.eliminate(g,p,phase)
                self.assertIn('🔴 <b>A&lt;&amp;&gt;</b>',m.game_text(g))
                self.assertNotIn('A<&>',m.game_text(g))
        g=self.sniper_game(); g['night_actions'].update(kill=[6],sniper={'5':1})
        out=await self.resolve(g); text=m.game_text(out)
        self.assertIn('🔴 <b>يوسف</b>',text); self.assertIn('🔴 <b>أحمد</b>',text)
        g=self.sniper_game(); g['night_actions']['sniper']={'5':3}
        out=await self.resolve(g); self.assertIn('🔴 <b>عمر</b>',m.game_text(out)); self.assertNotIn('🔴 <b>محمد</b>',m.game_text(out))
        g=self.sniper_game(); g['players'][4]['sniper_nights']=2
        out=await self.resolve(g); self.assertIn('🔴 <b>عمر</b>',m.game_text(out))
        out['phase']='day'; out['day_votes']=[]; out=await self.resolve(out)
        self.assertNotIn('🔴 <b>عمر</b>',m.game_text(out))

class OwnerTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = GameTests.asyncSetUp
    asyncTearDown = GameTests.asyncTearDown
    game = GameTests.game
    async def test_owner_alert_and_direct_group(self):
        from unittest.mock import patch
        user=types.SimpleNamespace(id=1,first_name='أحمد',last_name='علي',username='ahmed')
        g=self.game(); g.update(status='open',phase=None,inline_message_id=None,chat_id=-100123,message_id=7,chat_title='أصدقاء المافيا',chat_type='supergroup')
        await m.store.save(g)
        q=types.SimpleNamespace(data='b|test',from_user=user,inline_message_id=None,message=types.SimpleNamespace(chat=types.SimpleNamespace(id=-100123),message_id=7),answer=AsyncMock())
        with patch.object(m,'OWNER_CHAT_ID','12345'):
            await m.callback(types.SimpleNamespace(callback_query=q),self.ctx)
            await asyncio.gather(*list(m.owner_tasks))
            await m.callback(types.SimpleNamespace(callback_query=q),self.ctx)
        self.assertEqual(self.ctx.bot.send_message.await_count,1)
        kw=self.ctx.bot.send_message.call_args.kwargs
        self.assertEqual(kw['chat_id'],12345); self.assertNotIn('أصدقاء المافيا',kw['text']); self.assertNotIn('المكان:',kw['text']); self.assertNotIn('النوع:',kw['text']); self.assertIn('@ahmed',kw['text'])
        self.assertEqual(self.ctx.bot.edit_message_text.call_args.kwargs['message_id'],7)
        self.assertEqual((await m.store.get('test'))['phase'],'reveal')
    async def test_owner_inline_and_failure(self):
        from unittest.mock import patch
        g=self.game(); g['chat_type']='channel'
        user=types.SimpleNamespace(id=1,first_name='أحمد',last_name=None,username=None)
        with patch.object(m,'OWNER_CHAT_ID','12345'):
            m.notify_game_start(self.ctx,g,user)
            await asyncio.gather(*list(m.owner_tasks))
            text=self.ctx.bot.send_message.call_args.kwargs['text']
            self.assertNotIn('Inline Mode',text); self.assertNotIn('قناة',text); self.assertNotIn('المكان:',text); self.assertIn('أحمد',text)
            self.ctx.bot.send_message.side_effect=RuntimeError('offline')
            m.owner_notice(self.ctx,'test')
            await asyncio.gather(*list(m.owner_tasks))
        self.assertEqual(self.ctx.bot.send_message.await_count,2)

    async def test_official_channel_url(self):
        g = self.game()
        m.end_game(g, 'فريق المدنيين', '')
        rows = m.keyboard_for(g).inline_keyboard
        self.assertEqual(rows[0][0].url, 'https://t.me/maphiaaacanalll')

    async def test_channel_button_only_after_finish(self):
        from unittest.mock import patch
        g = self.game()
        url = 'https://t.me/example_channel'
        with patch.object(m, 'BOT_CHANNEL_URL', url):
            for status in ('open', 'running'):
                g['status'] = status
                self.assertFalse(any(getattr(b, 'url', None) for row in m.keyboard_for(g).inline_keyboard for b in row))
            m.end_game(g, 'فريق المدنيين', '')
            await m.publish_or_edit(self.ctx, g)
            rows = self.ctx.bot.edit_message_text.call_args.kwargs['reply_markup'].inline_keyboard
            self.assertEqual(len(rows), 1)
            self.assertEqual(len(rows[0]), 1)
            self.assertEqual(rows[0][0].url, url)
            self.assertEqual(rows[0][0].text, '📢 قناة البوت الرسمية')
            self.assertEqual(rows[0][0].style, 'primary')
            self.assertIn('<blockquote>', m.final_results_text(g))
        with patch.object(m, 'BOT_CHANNEL_URL', ''):
            self.assertFalse(m.keyboard_for(g).inline_keyboard)

class RecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import tempfile
        self.temp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.temp.name, 'state.db')
        m.store = m.Store(self.path); m.timer_tasks.clear()
        self.ctx = types.SimpleNamespace(bot=types.SimpleNamespace(edit_message_text=AsyncMock()))
    async def asyncTearDown(self):
        await self.stop_timers(); m.store.conn.close(); self.temp.cleanup()
    async def stop_timers(self):
        tasks=list(m.timer_tasks.values())
        for task in tasks: task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True); m.timer_tasks.clear()
    async def restart(self):
        await self.stop_timers(); m.store.conn.close(); m.store=m.Store(self.path)
        await m.post_init(self.ctx)
        for _ in range(30):
            await asyncio.sleep(0)
    def game(self, phase='night'):
        g=GameTests.game(self,phase)
        g['deadline']=time.time()-300
        g['players'][4].update(role='civilian',original_role='sniper',sniper_used=True,sniper_nights=2)
        g['night_actions']['kill']=[6,6]; g['day_votes']=[1,1]
        return g
    async def test_restart_preserves_phase_and_actions(self):
        for phase in ('night','day','reveal'):
            g=self.game(phase); await m.store.save(g); await self.restart()
            out=await m.store.get('test')
            for key in ('phase','round','players','night_actions','day_votes'):
                self.assertEqual(out[key],g[key])
            self.assertTrue(out['resumed']); self.assertFalse(out['pending_publish'])
            self.assertGreater(out['deadline'],time.time()+ (8 if phase=='reveal' else 28))
            self.assertIn('استئناف',self.ctx.bot.edit_message_text.call_args.kwargs['text'])
            await m.resolve_phase(self.ctx,g)
            self.assertEqual((await m.store.get('test'))['phase'],phase)
    async def test_restart_pending_finished(self):
        g=self.game(); m.end_game(g,'فريق المدنيين',''); g['pending_publish']=True
        await m.store.save(g); await self.restart(); out=await m.store.get('test')
        self.assertEqual(out['status'],'finished'); self.assertFalse(out['pending_publish']); self.assertNotIn('test',m.timer_tasks)
        self.assertEqual(self.ctx.bot.edit_message_text.call_args.kwargs['reply_markup'].inline_keyboard[0][0].url,m.BOT_CHANNEL_URL)
    async def test_restart_pending_transition(self):
        g=self.game(); g['players'][5]['alive']=False; g['phase']='day'; g['pending_publish']=True; g['deadline']=None
        await m.store.save(g); await self.restart(); out=await m.store.get('test')
        self.assertEqual(out['phase'],'day'); self.assertEqual(out['players'],g['players']); self.assertEqual(out['round'],g['round'])

class AdminResultTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = GameTests.asyncSetUp
    asyncTearDown = GameTests.asyncTearDown
    game = GameTests.game

    async def drain(self):
        await asyncio.gather(*list(m.owner_tasks))
        await asyncio.sleep(0)

    async def test_final_exact_copy_and_no_duplicate(self):
        g = self.game()
        m.end_game(g, 'فريق المدنيين', '')
        with patch.object(m, 'OWNER_CHAT_ID', '12345'):
            await m.schedule_phase(self.ctx, g)
            await self.drain()
            saved = await m.store.get(g['id'])
            self.assertTrue(saved['owner_result_sent'])
            self.assertFalse(saved['owner_result_pending'])
            kw = self.ctx.bot.send_message.call_args.kwargs
            public = self.ctx.bot.edit_message_text.call_args.kwargs
            self.assertEqual(kw['chat_id'], 12345)
            self.assertEqual(kw['text'], public['text'])
            self.assertEqual(kw['parse_mode'], 'HTML')
            self.assertEqual(kw['reply_markup'].inline_keyboard[0][0].url, m.BOT_CHANNEL_URL)
            await m.schedule_phase(self.ctx, saved)
            await m.post_init(self.ctx)
            await self.drain()
            self.assertEqual(self.ctx.bot.send_message.await_count, 1)

    async def test_failed_delivery_recovers_after_restart(self):
        g = self.game()
        m.end_game(g, 'فريق المافيا', '')
        with patch.object(m, 'OWNER_CHAT_ID', '12345'):
            self.ctx.bot.send_message.side_effect = RuntimeError('offline')
            self.assertTrue(await m.schedule_phase(self.ctx, g))
            await self.drain()
            self.assertTrue((await m.store.get(g['id']))['owner_result_pending'])
            self.ctx.bot.send_message.side_effect = None
            await m.post_init(self.ctx)
            await self.drain()
            self.assertTrue((await m.store.get(g['id']))['owner_result_sent'])
            self.assertEqual(self.ctx.bot.send_message.await_count, 2)

    async def test_missing_owner_and_unfinished_game(self):
        g = self.game()
        with patch.object(m, 'OWNER_CHAT_ID', '12345'):
            await m.schedule_phase(self.ctx, g)
            await self.drain()
            self.ctx.bot.send_message.assert_not_awaited()
        m.end_game(g, 'فريق المافيا', '')
        with patch.object(m, 'OWNER_CHAT_ID', ''):
            await m.schedule_phase(self.ctx, g)
            await self.drain()
            self.ctx.bot.send_message.assert_not_awaited()

if __name__=='__main__': unittest.main(verbosity=2)
