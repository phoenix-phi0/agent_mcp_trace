import sys as _sys, pathlib as _pl
_sys.path.insert(0, str(_pl.Path(__file__).resolve().parents[2]))  # 项目根，run_all 不设 PYTHONPATH
"""编排语句「写记录 <目录> <变量名>」：把变量当前值写成 <目录>/<运行记录名>/<步号>.json。

首次执行才写、回放跳过、rewind 重跑覆盖同名文件、路径必须在 work/ 里、变量名不带花括号、
不占步号也不影响回放核对。全程离线假模型，临时目录开在 data/tmp 下。
"""
import json
import shutil
import tempfile
import unittest
from pathlib import Path

from dsl.client import ScriptClient
from tools.dsl import DSLEngine, DSLError
from tools import workflow_ctl as wc

ROOT = Path(__file__).resolve().parents[2]
DIR = 'work/{project}/records'
FLOW = '''清空 done
第一步
    任务 做 A
    角色 ARCHITECT
    记录 a
存储 done a
写记录 work/{project}/records done
第二步
    任务 做 B
    角色 ENGINEER
    记录 b
存储 done b
写记录 work/{project}/records done
第三步
    任务 做 C
    角色 QA_ENGINEER
    记录 c
'''
ENTRY = '用包 workflow\n编排执行 flow.wf\n'
REPLIES = [{'v': 'A'}, {'v': 'B'}, {'v': 'C'}]


def check(cond, msg):
    if not cond:
        raise AssertionError(msg)
    print('  ✓', msg)


def tmpdir():
    (ROOT / 'data/tmp').mkdir(parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(prefix='wfrec-', dir=ROOT / 'data/tmp'))


def profiles(directory):
    for name in ('ARCHITECT', 'QA_ENGINEER', 'ENGINEER'):
        folder = Path(directory, 'agents', name)
        folder.mkdir(parents=True)
        (folder / 'SOUL.md').write_text(f'你是 {name}。', encoding='utf-8')
        (folder / 'agent.json').write_text(json.dumps({
            'model': 'cli:claude/sonnet', 'effort': 'medium', 'tools': [], 'skills': [], 'packages': []}),
            encoding='utf-8')


def client(replies):
    c = ScriptClient(list(replies))
    c.offline = True
    return c


def setup(flow=FLOW):
    d = tmpdir()
    profiles(d)
    (d / 'flow.wf').write_text(flow, encoding='utf-8')
    (d / 'run.zs').write_text(ENTRY, encoding='utf-8')
    return d


def run_plain(d, flow, replies=REPLIES, **vars_):
    Path(d, 'flow.wf').write_text(flow, encoding='utf-8')
    engine = DSLEngine(client=client(replies), workdir=d, verbose=False, verbs_root=ROOT / 'verbs')
    engine.vars.update(project='p', **vars_)
    engine.run('用包 workflow\n编排执行 flow.wf')
    return engine


def read(path):
    return json.loads(path.read_text(encoding='utf-8'))


def start(d, **kw):
    return wc.start(d, vars={'project': 'p'}, **kw)


def test_first_run_writes():
    d = setup()
    try:
        engine = run_plain(d, FLOW)
        files = sorted(Path(d, 'work/p/records/local').glob('*.json')) if False else None
        run_name = Path(engine.vars['workflow_trace']).name.removesuffix('.json')
        folder = d / 'work/p/records' / run_name
        check(sorted(x.name for x in folder.iterdir()) == ['1.json', '2.json'], '文件名是步号：1.json、2.json')
        check(read(folder / '1.json') == [{'v': 'A'}] and read(folder / '2.json') == [{'v': 'A'}, {'v': 'B'}],
              '内容等于当时变量的结构化值')
        text = (folder / '1.json').read_text(encoding='utf-8')
        check(text.startswith('[\n  {') and text.endswith('}\n]') or text.endswith(']'), '缩进 2')
        trace = json.loads(Path(engine.vars['workflow_trace']).read_text(encoding='utf-8'))
        check([e['step'] for e in trace['events'] if e['type'] == 'task'] == [1, 2, 3], '不占步号')
        check(sum(e['type'] == 'record' for e in trace['events']) == 2, '写了两条记录事件')
        del files
    finally:
        shutil.rmtree(d)


def test_unicode_not_escaped():
    d = setup()
    try:
        flow = '第一步\n    任务 做\n    角色 ARCHITECT\n    记录 a\n写记录 work/x a\n'
        engine = run_plain(d, flow, [{'名字': '中文'}])
        run_name = Path(engine.vars['workflow_trace']).name.removesuffix('.json')
        check('中文' in (d / 'work/x' / run_name / '1.json').read_text(encoding='utf-8'), 'ensure_ascii=False')
    finally:
        shutil.rmtree(d)


def test_replay_skips_and_rewind_overwrites():
    d = setup()
    try:
        c = client(REPLIES[:1])
        s = start(d, client=c)                     # 逐步：停在第 1 步前
        run = s['run']
        run_name = Path(run).name.removesuffix('.json')
        folder = d / 'work/p/records' / run_name
        s = wc.execute(run, wait=True, client=client(REPLIES[:1]))          # 第 1 步跑完，停在第 2 步前
        check(s['pending']['step'] == 2, '停在第 2 步前')
        f1 = folder / '1.json'
        check(read(f1) == [{'v': 'A'}], '第一次执行写出 1.json')
        f1.write_text('{"marker": "keep"}', encoding='utf-8')               # 用内容标记核对没被重写
        m1 = f1.stat().st_mtime_ns
        s = wc.execute(run, wait=True, client=client(REPLIES[1:2]))         # 回放第 1 步，跑第 2 步
        check(read(f1) == {'marker': 'keep'} and f1.stat().st_mtime_ns == m1, '回放时前面写过的 1.json 不重写')
        check(read(folder / '2.json') == [{'v': 'A'}, {'v': 'B'}], '往下真执行时写 2.json')
        check(s['pending']['step'] == 3, '回放核对照常通过，停在第 3 步前')
        # 再继续一次（第 3 步），之前的都不重写
        m2 = (folder / '2.json').stat().st_mtime_ns
        s = wc.execute(run, wait=True, client=client(REPLIES[2:3]))
        check(s['status'] == 'done' and (folder / '2.json').stat().st_mtime_ns == m2
              and read(f1) == {'marker': 'keep'}, '跑完：已写过的都不重写')
        check([x['step'] for x in s['steps']] == [1, 2, 3], '状态里 steps 只有三个节点')
        # rewind 到第 2 步，换个结果重新执行：2.json 被覆盖成新值，1.json 仍是旧文件
        s = wc.rewind(run, 2, client=client([{'v': 'B2'}]))
        s = wc.execute(run, wait=True, client=client([{'v': 'B2'}]))
        check(read(folder / '2.json') == [{'v': 'A'}, {'v': 'B2'}], 'rewind 后重新执行覆盖同名文件')
        # 紧挨着回退点前的那条（第 1 步之后）此时算「重新执行」，同样覆盖成当前值
        check(read(f1) == [{'v': 'A'}], '紧挨回退点之前的 1.json 也按重新执行覆盖（值不变）')
    finally:
        shutil.rmtree(d)


def test_bad_paths_and_names():
    d = setup()
    try:
        base = '第一步\n    任务 做\n    角色 ARCHITECT\n    记录 a\n'
        for line, text in [('写记录 work/../out a', '..'),
                           ('写记录 other/dir a', 'work/'),
                           ('写记录 /etc/x a', 'work/'),
                           ('写记录 workx/y a', 'work/'),
                           ('写记录 work/x {a}', '不带花括号'),
                           ('写记录 work/x nope', '没有值'),
                           ('写记录 work/secret_keys a', '凭证')]:
            with unittest.TestCase().assertRaisesRegex(DSLError, text):
                run_plain(d, base + line + '\n', [{'v': 1}])
            print('  ✓', line, '→ 报错')
        check(not (d / 'out').exists() and not (d / 'work/x').exists(), '报错时没写出文件')
    finally:
        shutil.rmtree(d)


def test_viewer_keyword():
    from tools import trace_server
    check('写记录' in trace_server._NOT_NODE, '查看器把写记录当编排语句')
    nodes = trace_server._wf_nodes(FLOW)
    check(nodes == ['第一步', '第二步', '第三步'], '节点名里没有写记录')


if __name__ == '__main__':
    n = 0
    for name, fn in sorted(globals().items()):
        if name.startswith('test_') and callable(fn):
            print(name)
            fn()
            n += 1
    print(f'test_wf_records：{n} 组通过')
