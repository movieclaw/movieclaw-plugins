"""仅使用内存网盘，覆盖整包匹配、字幕和视频一同整理及洗版还原。"""
import logging
import posixpath as pp
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
import p115_import as plugin
import p115api as api
import p115flow as flow
import p115stage as stage
import p115subs as subs
import p115board as board
from .test_flow import Context, Store, Ops, Pan, plan
from .test_stage import Fake, BASE, ROOT


def match(*paths):
    return subs.find([api.ShareFile(str(i),pp.basename(p),False,5,rel_path=p) for i,p in enumerate(paths)])


class Matches(unittest.TestCase):
    def test_multi_language_subfolders(self):
        video='Movie/Film.mkv'
        found, pending=match(video,'Movie/字幕/简体中文/film.SRT','Movie/Subs/Film.en.forced.ass','Movie/繁体.ssa','Movie/Film.zh-Hant.vtt')
        self.assertFalse(pending)
        self.assertEqual(set(found[video].values()),{'.chs.SRT','.en.forced.ass','.繁体.ssa','.zh-Hant.vtt'})

    def test_same_name_in_another_work_does_not_steal(self):
        first='A/01.mkv'; second='B/01.mkv'
        result,left=match(first,second,'B/subtitles/01.chs.srt','C/01.en.ass')
        self.assertEqual(result,{second:{'B/subtitles/01.chs.srt':'.chs.srt'}})
        self.assertEqual(left,['C/01.en.ass'])

    def test_distinct_seasons(self):
        a='Show/Season 01/Show.S01E01.mkv'; b='Show/Season 02/Show.S02E01.mkv'
        result,left=match(a,b,'Show/字幕/S02E01.zh.ass','Show/Subs/01.srt','Show/字幕/Other.S01E01.srt')
        self.assertEqual(result,{b:{'Show/字幕/S02E01.zh.ass':'.zh.ass'}})
        self.assertEqual(set(left),{'Show/Subs/01.srt','Show/字幕/Other.S01E01.srt'})

    def test_longest_stem_and_duplicate_languages(self):
        result,left=match('Film.mkv','Film.4K.mkv','Subs/Film.4K.zh.srt','字幕/Film.4K.zh.srt','en.ass')
        self.assertEqual(set(result['Film.4K.mkv'].values()),{'.zh.srt','.zh.alt2.srt'})
        self.assertEqual(left,['en.ass'])

    def test_bitmap_pair_and_cleanup(self):
        result,left=match('x.mkv','x.idx','x.sub','x.sup','x.txt')
        self.assertFalse(left)
        self.assertEqual(len(result['x.mkv']),3)
        self.assertTrue(flow.blocks_cleanup(api.Entry('1','x.idx',False,4)))

    def test_generic_sub_never_crosses_releases(self):
        result,left=match('Show.S01E01.720p.mkv','Show.S01E01.4K.mkv','Subs/S01E01.chs.srt','Subs/English.ass')
        self.assertFalse(result);self.assertEqual(len(left),2)

    def test_reject_mismatch_episode(self):
        result,left=match('A/Show.S01E01.mkv','A/Show.S01E010.srt','A/Subs/S02E01.srt')
        self.assertFalse(result);self.assertEqual(len(left),2)


class Integration(unittest.IsolatedAsyncioTestCase):
    async def test_real_staged_nested_subtitles_to_target(self):
        pan=Fake(); store=Store(); context=Context(); ops=Ops();ops.pan=pan
        ctx=SimpleNamespace(config=plugin.Settings(),logger=logging.getLogger('subs'))
        runner=SimpleNamespace(pan=pan,store=store,ops=ops,ctx=ctx)
        binding={'path':'影视基地/暂存','ids':[BASE,ROOT],'account':1}
        pan.files[ROOT].append(api.Entry('batch','batch',True))
        pan.files['batch']=[api.Entry('101','Show.S01E01.mkv',False,100),api.Entry('d','Subs',True)]
        pan.files['d']=[api.Entry('111','S01E01.chs.ass',False,50),api.Entry('112','Show.S01E01.en.forced.srt',False,30),api.Entry('113','Other.S01E01.srt',False,20)]
        await store.set('key',{'name':'batch','cid':'batch','ready':True,'binding':binding})
        await store.set('key:files',await stage.inventory(pan,'batch',context))
        result=plan();result.update(status='ready',year=2026,media_item_id=None,known_seasons=[1],templates=plugin.naming.Templates(episode_file='剧.2026.S01E01',season_dir='Season 01'),existing=[])
        with patch.object(plugin,'_recognize_input',new=AsyncMock(return_value=({'kind':'tv'},result))),patch.object(plugin,'_target',new=AsyncMock(return_value=result)):
            work=await stage.prepare(runner,context,'r',{'stage_key':'key','stage_binding':binding},plugin.PlanBody(link='x'),{})
        self.assertEqual(work['subtitle_count'],2)
        self.assertEqual(set(work['items'][0]['sub_ids']),{'111','112'})
        pipeline=flow.Flow(ctx,pan,ops,store,context,work,existing=ops.inventory)
        done=await pipeline.run()
        self.assertEqual(done['subtitle_count'],2)
        self.assertEqual(done['subtitle_unmatched'],['Subs/Other.S01E01.srt'])
        self.assertEqual({e.name for e in pan.files['target']},{'剧.2026.S01E01.mkv','剧.2026.S01E01.chs.ass','剧.2026.S01E01.en.forced.srt'})
        self.assertEqual([e.remote_id for e in pan.files['d']],['113'])
        self.assertFalse(pan.deletes)
        self.assertEqual(board.row_of({'result':done})['subtitle_pending_count'],1)

    async def test_auto_cleanup_restores_subtitle_name(self):
        old={'file_id':9,'name':'剧.2026.S01E01.mkv','size':80,'season':1,'episode':1,
             'remote_path':'网盘/日韩剧/剧 (2026)/Season 01/剧.2026.S01E01.mkv','missing':False,'cloud_only':True}
        pl=plan(old=[old]);pl['items'][0]['subs']=['Show.S01E01.chs.srt']
        pan=Pan();ops=Ops();ops.pan=pan;ops.old=[old]
        pan.sources=[api.Entry('1','Show.S01E01.mkv',False,100),api.Entry('2','Show.S01E01.chs.srt',False,30)]
        pan.files['target']=[api.Entry('9',old['name'],False,80)]
        ctx=SimpleNamespace(config=plugin.Settings(auto_cleanup_old=True),logger=logging.getLogger('subs'))
        pipeline=flow.Flow(ctx,pan,ops,Store(),Context(),pl,existing=ops.inventory)
        done=await pipeline.run()
        self.assertEqual(done['deleted'],[9])
        self.assertEqual(done['subtitle_count'],1)
        self.assertEqual({e.name for e in pan.files['target']},{'剧.2026.S01E01.mkv','剧.2026.S01E01.chs.srt'})

    async def test_restore_conflict_preserves_pair(self):
        pan=Pan();pan.files['target']=[api.Entry('1','tmp.mkv',False,20),api.Entry('2','tmp.en.srt',False,5),api.Entry('3','new.en.srt',False,6)]
        cp={'target_name':'tmp.mkv','restore_to':'new.mkv','target_id':'target','actual_size':20,'remote_id':'1','moved':True,
            'subtitles':{'sub':{'moved':True,'remote_id':'2','target_name':'tmp.en.srt','actual_size':5}}}
        job=flow.Flow(None,pan,None,Store(),Context(),plan(),existing=AsyncMock())
        job.state={'items':{'1':cp},'moved':{}}
        self.assertEqual(await job.restore_names(),[])
        self.assertEqual(pan.renames,0)
        self.assertTrue(job.state['name_restore_pending'])
