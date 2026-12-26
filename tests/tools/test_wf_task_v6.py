import sys as _sys, pathlib as _pl
_sys.path.insert(0, str(_pl.Path(__file__).resolve().parents[2]))  # 项目根，run_all 不设 PYTHONPATH
_sys.path.insert(0, str(_pl.Path(__file__).resolve().parent))
"""通用编排流程 v6（workflow_demo/task_v6.wf，入口 run_task_v6.zs）的离线剧本测试。

模型步骤用 ScriptClient 假回复；HUMAN 节点停下后用 wc.submit 交结果；机器人节点（指令）真走 cmd 指令表（tools/cmd.py），
但用临时 CMD_TABLE：在真实表上加一条假命令 say_note（照 expect_text 抄的条目，workflow 放行；steps 是本测试写的假脚本，按 text 决定最后一行 JSON 有没有「说明」、超时、没输出），
其余命令照真实表（check_evidence 真跑）。流程里命令名、格式名都不写死：命令名来自 step.command，检查命令来自 check_cmd，格式名来自入口默认值。格式 task_plan / task_next / task_step / task_spend / task_ledger 写进临时目录的 formats/
（正式的格式文件还没放进 workflow_demo/formats/，见 TASK_FORMATS）。临时目录开在 data/tmp 下，不联网、不碰 data/tmp/exprun_state。

覆盖：简单件走默认执行卡并通过 / step.agent 指定卡 / 花钱件 step.command 走机器人且 data.说明 被记下 / 命令没输出、没路由 → 没过并立刻卡住裁决；命令没说明 → 照常通过 /
执行卡说明为空 → 同上 / 命令状态失败（含超时）→ 没过、问题带 reason，不刹车 / spend=是先停给 HUMAN（同意走验收、不同意收尾）/ 二级调度派 spend 被拦下（派非花钱 command 照常交执行卡）/ 非花钱件带 command 交执行卡、参考文本里有 command / args / 花钱件同意后带 command 走机器人、没 command 没过并卡住 /
二级调度完成后一级 done 只有一条父任务记录（结论缺出处先打回）/ 记录文件按步号写出 / 同一件连着 3 次没过进卡住裁决 / 问人后继续、无法完成就收尾 /
收尾和报告要求出处并列出没执行的步骤 / 机器人结果带 reason（超时是 timeout）/ check_cmd 路由 / 流程文件里搜不到领域词。
"""
import copy
import json
import os
import shutil
import sys
import uuid
from pathlib import Path

from tools import cmd
from tools import workflow_ctl as wc
import test_wf_exp_task as v1
import test_wf_exp_task_v3 as v3

ROOT = v1.ROOT
check, client, acc, ledger, REPORT, names, roles = (
    v1.check, v1.client, v1.acc, v1.ledger, v1.REPORT, v1.names, v1.roles)
EXP = v1.EXP

# ---- 格式（正式文件还没放进 workflow_demo/formats/，测试写进临时目录）----
_OBJ = {'type': 'object'}
TASK_FORMATS = {
    'task_plan': {'type': 'object', 'required': ['id', 'summary', 'steps'], 'properties': {
        'id': {'type': 'string'}, 'summary': {'type': 'string'}, 'hypothesis': {'type': 'string'},
        'steps': {'type': 'array', 'items': {'type': 'object', 'required': ['name'], 'properties': {'name': {'type': 'string'}}}}}},
    'task_next': {'type': 'object', 'required': ['action', 'why'], 'properties': {
        'action': {'enum': ['派活', '问人', '完成', '上报']}, 'complexity': {'enum': ['简单', '复杂']},
        'verify': {'enum': ['是', '否']}, 'why': {'type': 'string'}, 'progress': {'type': 'string'},
        'question': {'type': 'string'}, 'step': {'type': 'object'},
        'conclusion': {'type': 'object', 'properties': {
            '说明': {'type': 'string'}, '出处步号': {'type': 'array'}, '出处文件': {'type': 'array'}}}}},
    'task_step': {'type': 'object', 'required': ['status', 'summary'], 'properties': {
        'status': {'enum': ['完成', '部分完成', '无法完成']}, 'summary': {'type': 'string'}, 'note': {'type': 'string'},
        'outputs': {'type': 'array'}, '依据': {'type': 'array'}}},
    'task_spend': {'type': 'object', 'required': ['decide', 'note'], 'properties': {
        'decide': {'enum': ['同意', '不同意']}, 'note': {'type': 'string'}}},
    'task_ledger': {'type': 'object', 'required': ['id', 'status', 'conclusion'], 'properties': {
        'id': {'type': 'string'}, 'status': {'enum': ['完成', '中止']}, 'conclusion': {'type': 'string'}}},
}
DOMAIN_WORDS = ['提交运行', '监控取回', '预登记', '判线', '留出', 'holdout', 'exprun', 'exp_step', 'exp_check', 'exp_next',
                '实验']

FAKE = '''import json, sys, time
text = sys.argv[1]
if text == 'slow':
    print('开始了', flush=True)
    time.sleep(30)
elif text == 'good':
    print('匹配了')
    print(json.dumps({'ok': True, '说明': '文本匹配了'}, ensure_ascii=False))
elif text == 'nonote':
    print(json.dumps({'ok': True}))
elif text == 'failnote':
    print(json.dumps({'ok': False, '说明': '没匹配上'}, ensure_ascii=False))
    sys.exit(1)
'''


FAKE2 = '''import json, os, sys
kind, job = sys.argv[1], sys.argv[2]
here = os.path.dirname(os.path.abspath(__file__))
if kind == 'ctx':
    trace = sys.argv[3]
    body = open(trace, encoding='utf-8').read() if os.path.isfile(trace) else ''
    open(os.path.join(here, 'ran_ctx_' + job), 'w').write(trace)
    print(json.dumps({'trace': trace, 'exists': bool(body), 'has_approval': '同意' in body}, ensure_ascii=False))
else:
    open(os.path.join(here, 'ran_mark_' + job), 'w').write('x')
    print(json.dumps({'ok': True}))
'''


def tmp_root():
    (ROOT / 'data/tmp').mkdir(parents=True, exist_ok=True)
    p = ROOT / 'data/tmp' / f'wf_task6_{uuid.uuid4().hex[:6]}'
    p.mkdir(parents=True)
    return p


def use_table(tmp):
    """真实指令表的副本 + 一条假命令 say_note（超时 2 秒），其余不动。"""
    tmp.mkdir(parents=True, exist_ok=True)
    fake = tmp / 'fake_cmd.py'
    fake.write_text(FAKE, encoding='utf-8')
    table = json.loads(cmd.TABLE.read_text(encoding='utf-8'))
    base = next(c for c in table['commands'] if c['name'] == 'expect_text')
    extra = copy.deepcopy(base)
    extra.update(name='say_note', doc='测试用假命令：按 text 输出带「说明」的最后一行 JSON',
                 steps=[f'{sys.executable} {fake} {{text}} {{pattern}}'], timeout=2)
    table['commands'].append(extra)
    # ctx_echo：trace 参数标了取流程上下文（同真实表里的花钱确认）；mark_run：跑了就留标记文件
    fake2 = tmp / 'fake_cmd2.py'
    fake2.write_text(FAKE2, encoding='utf-8')
    jobp = {'type': 'text', 'required': True, 'max_len': 64, 'pattern': '[a-z0-9_-]{3,64}'}
    for name, params, steps in (
            ('ctx_echo', {'job': jobp, 'trace': {'type': 'text', 'required': True, 'max_len': 500, 'context': 'workflow_trace'}},
             f'{sys.executable} {fake2} ctx {{job}} {{trace}}'),
            ('mark_run', {'job': jobp}, f'{sys.executable} {fake2} mark {{job}}')):
        more = copy.deepcopy(base)
        more.update(name=name, doc='测试用假命令', params=params, steps=[steps], timeout=10)
        table['commands'].append(more)
    path = tmp / 'cmd_table.json'
    path.write_text(json.dumps(table, ensure_ascii=False), encoding='utf-8')
    os.environ['CMD_TABLE'] = str(path)
    os.environ['CMD_HOME'] = str(tmp / 'cmd_home')


def setup(tmp):
    demo, d = v1.setup(tmp)
    for name, schema in TASK_FORMATS.items():
        (demo / 'formats' / f'{name}.json').write_text(json.dumps(schema, ensure_ascii=False), encoding='utf-8')
    return demo, d


def plan_reply():
    return {'id': 'T1', 'summary': '测试用的一轮', 'hypothesis': '能跑通', 'steps': [{'name': '做事'}]}


def stp(name, **kw):
    return {'name': name, 'detail': f'做{name}', 'inputs': [], 'outputs': [], 'acceptance': f'{name}做完', **kw}


def nx(action='派活', step=None, complexity='简单', verify='否', why='接着做', **kw):
    r = {'action': action, 'why': why, 'progress': '进行中', 'complexity': complexity, 'verify': verify, **kw}
    if step is not None:
        r['step'] = step
    return r


def concl(note='全部做完，结果符合完成标准', steps=(1,), files=('README.md',)):
    return {'说明': note, '出处步号': list(steps), '出处文件': list(files)}


def res(summary='做完了，结果在 README.md', **kw):
    return {'status': '完成', 'summary': summary, 'outputs': [], **kw}


def cmd_step(name, text, **kw):
    """带 command 的步骤。默认是花钱件（spend=是，同意后由机器人执行）；传 spend='否' 就是非花钱件（交执行卡）。"""
    kw.setdefault('spend', '是')
    return stp(name, command='say_note', args={'text': text, 'pattern': 'x'}, **kw)


AGREE = {'decide': '同意', 'note': '上限 10 元'}


def finish_replies():
    return [nx('完成', conclusion=concl()), acc(), ledger(), REPORT]


def drive(demo, c, humans=(), **extra):
    """启动 → 批准提纲 → 遇到 HUMAN 节点就按顺序交 humans，直到跑完或停在别处。"""
    # 入口默认格式现在是正式格式（exp_plan 等，字段多）；剧本测试用最小格式，经入口参数换成测试里写的 task_*
    fmts = {'plan_fmt': 'task_plan', 'step_fmt': 'task_step', 'spend_fmt': 'task_spend', 'ledger_fmt': 'task_ledger'}
    s = wc.start(demo, entry='run_task_v6.zs', mode='auto', wait=True, client=c,
                 vars={'content': '测试需求', 'project': EXP, 'exp_root': str(demo / 'work'), **{**fmts, **extra}})
    s = v3.go(s, c)
    humans = list(humans)
    while s['status'] == 'waiting' and (s.get('pending') or {}).get('role') == 'HUMAN' and humans:
        s = v3.submit(s, humans.pop(0), c)
    return s


def node_results(s, name):
    return [x['result'] for x in wc.status(s['run'], detail=True)['steps'] if x['name'] == name and 'result' in x]


def rec_files(demo, s):
    folder = demo / 'work' / EXP / 'records' / Path(s['run']).name.removesuffix('.json')
    return {int(p.stem): json.loads(p.read_text(encoding='utf-8')) for p in folder.glob('*.json')} if folder.is_dir() else {}


def recs(demo, s):
    """记录文件里的每条记录（按步号）。"""
    return [r for _, v in sorted(rec_files(demo, s).items()) for r in (v if isinstance(v, list) else [v])]


def by_name(demo, s, name):
    return [r for r in recs(demo, s) if r.get('name') == name]


def prompts(c, node):
    return [x['prompt'] for x in c.calls if f'本次调用：{node}' in x['prompt']]


def role_of(s, name):
    return [x['role'] for x in s['steps'] if x['name'] == name]


def check_ok(s, c=None):
    check(s['status'] == 'done', f'跑完（{s["status"]} {s.get("error")} {s.get("pending", {}).get("name")} {names(s)}）')


def run():
    tmp = tmp_root()
    old_env = {k: os.environ.get(k) for k in ('CMD_TABLE', 'CMD_HOME')}
    real_state = Path(__file__).resolve().parents[2] / 'data/tmp/exprun_state'
    real_before = sorted(p.name for p in real_state.iterdir()) if real_state.is_dir() else None
    try:
        use_table(tmp / 'table')

        # 1. 简单件走默认执行卡并通过；记录文件按步号写出；done 里一条
        demo, d = setup(tmp / 'a')
        c = client([plan_reply(), nx(step=stp('甲')), res(), *finish_replies()])
        s = drive(demo, c)
        check_ok(s)
        check(names(s) == ['规划', '调度', '执行', '调度', '整体验收', '收尾', '写报告'], f'(1) 步骤顺序（{names(s)}）')
        check(role_of(s, '执行') == ['EXP_ENGINEER'], f'(1) 没写 step.agent 就交默认执行卡（{role_of(s, "执行")}）')
        files = rec_files(demo, s)
        check(sorted(files) == [3], f'(1) 记录文件按步号写：执行是第 3 步 → 3.json（{sorted(files)}）')
        r = files[3][0]
        check(r['name'] == '甲' and r['state'] == '通过' and r['executed'] == '是' and r['executor'] == 'EXP_ENGINEER'
              and r['note'] == '做完了，结果在 README.md' and r['result']['summary'] == r['note'] and r['parent'] == '无',
              f'(1) 记录有 name / state / executed / executor / note / 原样结果（{r}）')
        check('"state": "通过"' in prompts(c, '调度')[1] and '甲' in prompts(c, '调度')[1], '(1) 下一轮调度在 done 里看到这条')
        last = prompts(c, '写报告')[0]
        check('出处' in last and '记录文件' in last and '未执行或没说明的步骤' in last,
              '(1) 报告任务要求每条结论写出处（文件路径或记录文件 / 步号）并单列没执行或没给说明的步骤')

        # 2. step.agent 指定卡
        demo, d = setup(tmp / 'b')
        c = client([plan_reply(), nx(step=stp('乙', agent='EXP_ENGINEER_LITE')), res(), *finish_replies()])
        s = drive(demo, c)
        check_ok(s)
        check(role_of(s, '执行') == ['EXP_ENGINEER_LITE'], f'(2) step.agent 指定的卡执行（{role_of(s, "执行")}）')
        check(by_name(demo, s, '乙')[0]['executor'] == 'EXP_ENGINEER_LITE', '(2) 记录里 executor 是指定的卡')

        # 3. 花钱件（spend=是）同意后带 command 走机器人，data.说明 被记下；结果里带 reason（正常是空串）
        demo, d = setup(tmp / 'c')
        c = client([plan_reply(), nx(step=cmd_step('丙', 'good')), acc(), *finish_replies()])
        s = drive(demo, c, humans=[AGREE])
        check_ok(s)
        check(roles(s)[names(s).index('命令执行')] == 'ROBOT' and '执行' not in names(s), f'(3) 机器人节点执行，没调执行卡（{names(s)}）')
        r = by_name(demo, s, '丙')[0]
        check(r['executor'] == 'cmd:say_note' and r['note'] == '文本匹配了' and r['state'] == '通过' and r['executed'] == '是',
              f'(3) data.说明 记成 note，executor 是 cmd:命令名（{r}）')
        res3 = node_results(s, '命令执行')[0]
        check(set(res3) >= {'状态', '结果', 'exit_code', 'command', 'args', 'data', 'reason'} and res3['reason'] == ''
              and res3['data']['说明'] == '文本匹配了', f'(3) 机器人结果沿用原格式并多一个 reason（{sorted(res3)}）')

        # 4. 命令成功但没有说明 → 照常通过，记录里有原样结果（不卡住）
        demo, d = setup(tmp / 'd')
        c = client([plan_reply(), nx(step=cmd_step('丁', 'nonote')), acc(), *finish_replies()])
        s = drive(demo, c, humans=[AGREE])
        check_ok(s)
        check('卡住裁决' not in names(s) and names(s)[:4] == ['规划', '调度', '花钱确认', '命令执行'],
              f'(4) 命令没说明：不卡住（{names(s)}）')
        r = by_name(demo, s, '丁')[0]
        check(r['state'] == '通过' and r['executed'] == '是' and r['note'] == '无' and not r['blank'],
              f'(4) 记录：通过、note 记无、没有问题（{r["state"]} {r["note"]} {r["blank"]}）')
        check(set(r['result']) >= {'状态', '结果', 'exit_code', 'command', 'args', 'data', 'reason'}
              and r['result']['data'] == {'ok': True},
              f'(4) 记录里是引擎原样结果（{r["result"]}）')
        check('没有给出说明' not in prompts(c, '写报告')[0], '(4) 机器人步骤没进「没给说明」')

        # 5. 执行卡交的结果说明字段为空 → 同上
        demo, d = setup(tmp / 'e')
        c = client([plan_reply(), nx(step=stp('戊')), res(summary=''), acc('需修改', task='写说明'), *finish_replies()])
        s = drive(demo, c)
        check_ok(s)
        check(names(s)[:5] == ['规划', '调度', '执行', '卡住裁决', '调度'] and '验收' not in names(s),
              f'(5) 执行卡说明为空：没过、立刻卡住裁决（{names(s)}）')
        r = by_name(demo, s, '戊')[0]
        check(r['state'] == '没过' and '没有给出说明' in r['blank'][0] and 'summary' in r['blank'][0], f'(5) 问题写没有给出说明（{r["blank"]}）')

        # 5b. 执行卡的说明固定取格式里的 summary（note 字段不影响）
        demo, d = setup(tmp / 'e2')
        c = client([plan_reply(), nx(step=stp('己')), res(summary='看这个', note='不看这个'), *finish_replies()])
        s = drive(demo, c)
        check_ok(s)
        check(by_name(demo, s, '己')[0]['note'] == '看这个', '(5b) 说明固定取 summary 字段')

        # 6. 命令没输出 → 没有执行结果，立刻卡住裁决
        demo, d = setup(tmp / 'f')
        c = client([plan_reply(), nx(step=cmd_step('庚', 'silent')), acc('需修改', task='换办法'), *finish_replies()])
        s = drive(demo, c, humans=[AGREE])
        check_ok(s)
        r = recs(demo, s)[0]
        check(r['state'] == '没过' and '没有执行结果' in r['blank'][0] and '卡住裁决' in names(s)[:6],
              f'(6) 庚：没有执行结果，没过并立刻卡住裁决（{r["blank"]} {names(s)[:5]}）')

        # 6b. 命令不在命令表：引擎在这一步报错并停下（不静默、不执行），不再是流程里写死的路由
        demo, d = setup(tmp / 'g')
        c = client([plan_reply(), nx(step=stp('辛', command='no_such_cmd', args={}, spend='是'))])
        s = drive(demo, c, humans=[AGREE])
        pend = s.get('pending') or {}
        check(s['status'] == 'waiting' and '不在命令表' in pend.get('last_error', '') and 'no_such_cmd' in pend.get('last_error', ''),
              f'(6b) 命令不在命令表：停在命令执行并写明原因（{s["status"]} {pend.get("last_error")}）')
        check(recs(demo, s) == [], '(6b) 没有执行、没有记录')

        # 7. 命令状态失败 → 没过（问题里带 reason），不刹车（记 fixme，调度接着派）
        demo, d = setup(tmp / 'h')
        c = client([plan_reply(), nx(step=cmd_step('壬', 'failnote')), *finish_replies()])
        s = drive(demo, c, humans=[AGREE])
        check_ok(s)
        r = by_name(demo, s, '壬')[0]
        check(r['state'] == '没过' and r['note'] == '没匹配上' and '卡住裁决' not in names(s), f'(7) 命令失败：没过但不卡住（{r["state"]}）')
        check('reason=' in r['problems'], f'(7) 问题里带 reason（{r.get("problems")}）')

        # 8. 超时被杀：结果里 reason=timeout，状态失败 → 没过，问题里能看出超时，不刹车
        demo, d = setup(tmp / 'i')
        c = client([plan_reply(), nx(step=cmd_step('癸', 'slow')), *finish_replies()])
        s = drive(demo, c, humans=[AGREE])
        check_ok(s)
        res8 = node_results(s, '命令执行')[0]
        check(res8['reason'] == 'timeout' and res8['exit_code'] != 0 and res8['状态'] == '失败', f'(8) 机器人结果带 reason=timeout（{res8["reason"]} {res8["exit_code"]}）')
        r8 = by_name(demo, s, '癸')[0]
        check(r8['state'] == '没过' and 'reason=timeout' in r8['problems'] and '卡住裁决' not in names(s),
              f'(8) 没过，问题里写着 reason=timeout，不卡住（{r8["state"]} {r8.get("problems")}）')

        # 9. spend=是：先停给 HUMAN；不同意 → 不执行，收尾
        demo, d = setup(tmp / 'j')
        c = client([plan_reply(), nx(step=stp('花钱件', spend='是')), ledger(status='中止'), REPORT])
        s = drive(demo, c, humans=[{'decide': '不同意', 'note': '太贵'}])
        check_ok(s)
        check(names(s) == ['规划', '调度', '花钱确认', '收尾', '写报告'] and role_of(s, '花钱确认') == ['HUMAN'],
              f'(9) spend=是 先停给 HUMAN，不同意就收尾，没有执行（{names(s)}）')
        r = by_name(demo, s, '花钱件')[0]
        check(r['state'] == '未执行' and r['executed'] == '否' and r['executor'] == '无', f'(9) 记录：未执行、executed=否（{r}）')
        check('太贵' in prompts(c, '收尾')[0], '(9) 收尾看得到人为什么不同意（halt）')

        # 9b. 花钱件同意但没有 command → 没过、立刻卡住裁决，不交执行卡也不调机器人
        demo, d = setup(tmp / 'k')
        c = client([plan_reply(), nx(step=stp('花钱件', spend='是')), acc('需修改', task='补命令'), *finish_replies()])
        s = drive(demo, c, humans=[AGREE])
        check_ok(s)
        check(names(s)[:4] == ['规划', '调度', '花钱确认', '卡住裁决'] and '执行' not in names(s) and '命令执行' not in names(s),
              f'(9b) 花钱件没 command：不交执行卡、不调机器人，直接卡住裁决（{names(s)}）')
        r = by_name(demo, s, '花钱件')[0]
        check(r['state'] == '没过' and r['executed'] == '否' and '花钱步骤没有给出提交命令' in r['blank'][0],
              f'(9b) 记录：没过、executed=否、问题写没有给出提交命令（{r["state"]} {r["executed"]} {r["blank"]}）')
        check('花钱步骤没有给出提交命令' in prompts(c, '卡住裁决')[0], '(9b) 卡住裁决看得到原因')

        # 10. 二级调度派 spend 被拦下，交回一级调度；一级 done 只有拦下的父任务记录
        demo, d = setup(tmp / 'l')
        c = client([plan_reply(),
                    nx(step=stp('父一', acceptance='都做完'), complexity='复杂'),
                    nx(step=cmd_step('越权花钱', 'good')),
                    *finish_replies()])
        s = drive(demo, c)
        check_ok(s)
        check('花钱确认' not in names(s) and '执行' not in names(s) and '命令执行' not in names(s),
              f'(10) 二级调度派 spend：拦下，没进花钱确认、没执行、没调命令（{names(s)}）')
        check(names(s).count('二级调度') == 1 and names(s).count('调度') == 2, f'(10) 拦下后交回一级调度（{names(s)}）')
        rs = recs(demo, s)
        check([r['state'] for r in rs] == ['拦下'] and rs[0]['executed'] == '否' and rs[0]['refused']['spend'] == '是',
              f'(10) 记录文件：拦下，写着被拦的是 spend（{rs}）')
        check('拦下' in prompts(c, '调度')[-1] and '父一' in prompts(c, '调度')[-1], '(10) 一级 done 里有拦下的父任务记录')

        # 10b. 二级调度派 command（非花钱）→ 照常交执行卡，流程不跑命令，不拦下
        demo, d = setup(tmp / 'l2')
        c = client([plan_reply(),
                    nx(step=stp('父二', acceptance='都做完'), complexity='复杂'),
                    nx(step=cmd_step('查一下', 'good', spend='否')), res('查完了，见 README.md'),
                    nx('完成', conclusion=concl('做完了', steps=(4,))),
                    acc(),
                    *finish_replies()])
        s = drive(demo, c)
        check_ok(s)
        check('命令执行' not in names(s) and names(s).count('执行') == 1 and '"state": "拦下"' not in prompts(c, '调度')[-1],
              f'(10b) 二级调度派非花钱 command：交执行卡，没拦下，流程没跑命令（{names(s)}）')
        check(by_name(demo, s, '查一下')[0]['state'] == '通过', '(10b) 子任务通过')

        # 10c. 非花钱件带 command 也交执行卡，command / args 在执行卡的参考文本里
        demo, d = setup(tmp / 'l3')
        c = client([plan_reply(), nx(step=cmd_step('取回件', 'good', spend='否', agent='EXP_ENGINEER_LITE')), res('取回了，见 README.md'),
                    *finish_replies()])
        s = drive(demo, c)
        check_ok(s)
        check(names(s)[:3] == ['规划', '调度', '执行'] and '命令执行' not in names(s) and role_of(s, '执行') == ['EXP_ENGINEER_LITE'],
              f'(10c) 非花钱件带 command：交 step.agent 指定的卡，流程不跑命令（{names(s)} {role_of(s, "执行")}）')
        p = prompts(c, '执行')[0]
        check('say_note' in p and '"command"' in p and '"args"' in p and '"text": "good"' in p,
              '(10c) 执行卡参考文本里看得到 command / args')
        r = by_name(demo, s, '取回件')[0]
        check(r['executor'] == 'EXP_ENGINEER_LITE' and r['state'] == '通过' and r['note'] == '取回了，见 README.md', f'(10c) 记录（{r}）')

        # 11. 二级调度完成：一级 done 只有一条父任务记录，子任务在 subdone 与记录文件里；结论缺出处先被打回
        demo, d = setup(tmp / 'm')
        c = client([plan_reply(),
                    nx(step=stp('父任务', acceptance='两件都做完'), complexity='复杂'),
                    nx(step=stp('子甲')), res('子甲做完，见 README.md'),
                    nx(step=stp('子乙')), res('子乙做完，见 README.md'),
                    nx('完成', conclusion={'说明': '做完了', '出处步号': [], '出处文件': []}),
                    nx('完成', conclusion=concl('两件都做完', steps=(1, 2))),
                    acc(),
                    *finish_replies()])
        s = drive(demo, c)
        check_ok(s)
        ns = names(s)
        check(ns.count('二级调度') == 4 and ns.count('子目标验收') == 1 and ns.count('执行') == 2,
              f'(11) 结论缺出处：没进子目标验收，打回二级调度（{ns}）')
        check('出处' in prompts(c, '二级调度')[3] and '缺少出处' in prompts(c, '二级调度')[3], '(11) 打回的意见 parent_feedback 写着缺出处')
        check('子甲' in prompts(c, '二级调度')[1] and '子乙' not in prompts(c, '二级调度')[1], '(11) 二级调度看到本父任务的 subdone')
        check('子甲' in prompts(c, '子目标验收')[0] and '子乙' in prompts(c, '子目标验收')[0], '(11) 子目标验收用 subdone 核对')
        top = prompts(c, '整体验收')[0]
        check(top.count('"state": "完成"') == 1 and '父任务' in top and '子甲' not in top and '子乙' not in top,
              '(11) 一级 done 里只有一条父任务记录（结论 + 验收意见），没有子任务')
        check('两件都做完' in top and '"decide": "通过"' in top, '(11) 父任务记录带结论和验收意见')
        rs = recs(demo, s)
        check([r['name'] for r in rs] == ['子甲', '子乙', '父任务'], f'(11) 记录文件：两个子任务 + 一条父任务（{[r["name"] for r in rs]}）')
        check(by_name(demo, s, '子甲')[0]['parent'] == '父任务', '(11) 子任务记录里写着所属父任务')
        check(sorted(rec_files(demo, s)) == sorted(set(rec_files(demo, s))) and len(rec_files(demo, s)) == 3,
              '(11) 记录文件按步号各写一个，没有互相覆盖')

        # 12. 同一件连着 3 次没过 → 卡住裁决（之前不刹车）
        demo, d = setup(tmp / 'n')
        bad = [nx(step=stp('难件'), verify='是'), res(), acc('需修改', task='改')]
        c = client([plan_reply(), *bad, *bad, *bad, acc('需修改', task='换个办法'), *finish_replies()])
        s = drive(demo, c)
        check_ok(s)
        ns = names(s)
        check(ns.count('验收') == 3 and ns.count('卡住裁决') == 1 and ns.index('卡住裁决') > len(ns) - 1 - ns[::-1].index('验收'),
              f'(12) 连着 3 次没过才卡住裁决，且只有一次（{ns}）')
        check(len([r for r in by_name(demo, s, '难件') if r['state'] == '没过']) == 3, '(12) 三次都记了没过')
        check('retry' in prompts(c, '执行')[1] and '改' in prompts(c, '执行')[1], '(12) 重做时执行拿到上次没过的原因（retry）')

        # 12b. 中间换了别的件就不算连着
        demo, d = setup(tmp / 'o')
        badn = lambda n: [nx(step=stp(n), verify='是'), res(), acc('需修改', task='改')]
        c = client([plan_reply(), *badn('甲件'), *badn('甲件'), *badn('乙件'), *badn('甲件'), *finish_replies()])
        s = drive(demo, c)
        check_ok(s)
        check('卡住裁决' not in names(s), f'(12b) 同名没有连着 3 次，不刹车（{names(s)}）')

        # 13. 问人：status 写完成就继续；无法完成就收尾
        demo, d = setup(tmp / 'p')
        c = client([plan_reply(), nx('问人', question='选 A 还是 B？'), nx(step=stp('丑')), res(), *finish_replies()])
        s = drive(demo, c, humans=[{'status': '完成', 'summary': '选 A', 'outputs': []}])
        check_ok(s)
        check(names(s)[:6] == ['规划', '调度', '问人', '调度', '执行', '调度'] and '选 A' in prompts(c, '调度')[1],
              f'(13) 问人后继续，口径进了 rulings（{names(s)}）')
        demo, d = setup(tmp / 'q')
        c = client([plan_reply(), nx('问人', question='选 A 还是 B？'), ledger(status='中止'), REPORT])
        s = drive(demo, c, humans=[{'status': '无法完成', 'summary': '都不选', 'outputs': []}])
        check_ok(s)
        check(names(s) == ['规划', '调度', '问人', '收尾', '写报告'], f'(13) 问人答无法完成：收尾（{names(s)}）')

        # 14. check_cmd 路由：check_evidence 通过 / 不通过；不认识的检查命令 → 没有执行结果、卡住裁决
        evid = {'依据': [{'出处': 'README.md:1', '原文': '# 测试用实验目录'}]}
        demo, d = setup(tmp / 'r')
        c = client([plan_reply(), nx(step=stp('带依据件')), res(**evid), *finish_replies()])
        s = drive(demo, c, check_cmd='check_evidence')
        check_ok(s)
        check('执行后检查' in names(s) and by_name(demo, s, '带依据件')[0]['state'] == '通过', f'(14) 检查通过（{names(s)}）')
        demo, d = setup(tmp / 's')
        c = client([plan_reply(), nx(step=stp('没依据件')), res(), *finish_replies()])
        s = drive(demo, c, check_cmd='check_evidence')
        check_ok(s)
        r = by_name(demo, s, '没依据件')[0]
        check(r['state'] == '没过' and r['check']['状态'] == '失败', f'(14) 检查没过 → 没过（{r["check"]}）')
        # 14b. 检查命令不在命令表：引擎在检查这一步报错停下，不静默
        demo, d = setup(tmp / 't')
        c = client([plan_reply(), nx(step=stp('未知检查件')), res()])
        s = drive(demo, c, check_cmd='no_such_check')
        pend = s.get('pending') or {}
        check(s['status'] == 'waiting' and pend.get('name') == '执行后检查' and '不在命令表' in pend.get('last_error', ''),
              f'(14b) 检查命令不在命令表：停在执行后检查并写明原因（{s["status"]} {pend.get("last_error")}）')
        # 14c. check_cmd 有值时，独立验收后的抽查依据也用它；为无则没有抽查依据
        demo, d = setup(tmp / 'u')
        c = client([plan_reply(), nx(step=stp('验收件'), verify='是'), res(**evid), acc(), *finish_replies()])
        s = drive(demo, c, check_cmd='check_evidence')
        check_ok(s)
        check(names(s)[:7] == ['规划', '调度', '执行', '执行后检查', '验收', '抽查依据', '调度'], f'(14c) check_cmd 有值：验收后抽查依据（{names(s)}）')

        # 15. 流程文件里搜不到领域词；跳转上限都是 200；搜不到任何具体命令名、格式名
        text = (ROOT / 'workflow_demo' / 'task_v6.wf').read_text(encoding='utf-8')
        found = [w for w in DOMAIN_WORDS if w in text]
        check(not found, f'(15) task_v6.wf 里没有领域词（{found}）')
        concrete = [w for w in ('expect_text', 'file_size', 'dir_test', 'check_evidence', 'task_', 'accept_check', 'record_note',
                                'note_field', 'say_note') if w in text]
        check(not concrete, f'(15) task_v6.wf 里没有具体的命令名、格式名（{concrete}）')
        check('指令 {cur.0.command} {cur.0.args}' in text and '指令 {check_cmd}' in text and '格式 {step_fmt}' in text,
              '(15) 命令、检查命令、格式都用变量写')

        # 16. 记录里的 step 是引擎步号（_step），等于记录文件名；二级调度看到子任务记录的 step
        demo, d = setup(tmp / 'v')
        c = client([plan_reply(),
                    nx(step=stp('父任务', acceptance='做完'), complexity='复杂'),
                    nx(step=stp('子甲')), res('子甲做完，见 README.md'),
                    nx('完成', conclusion=concl('做完了', steps=(4,))),
                    acc(),
                    *finish_replies()])
        s = drive(demo, c)
        check_ok(s)
        files = rec_files(demo, s)
        check(files and all((v[0] if isinstance(v, list) else v)['step'] == k for k, v in files.items()),
              f'(16) 记录里的 step 等于记录文件的步号（{ {k: (v[0] if isinstance(v, list) else v).get("step") for k, v in files.items()} }）')
        sub = by_name(demo, s, '子甲')[0]
        check(sub['step'] == names(s).index('执行') + 1, f'(16) 子甲记录的 step 是执行节点的步号（{sub["step"]} {names(s)}）')
        check(f'"step": {sub["step"]}' in prompts(c, '二级调度')[1], '(16) 二级调度在 done 里看到子任务的 step')
        top = by_name(demo, s, '父任务')[0]
        check(top['step'] == names(s).index('子目标验收') + 1, f'(16) 父任务记录的 step 是子目标验收节点的步号（{top["step"]}）')
        import re
        maxes = {int(x) for x in re.findall(r'跳转 \w+ 最大 (\d+)', text)}
        check(maxes == {200}, f'(15) 所有跳转上限都是 200（{maxes}）')

        # 17. 花钱件 step.commands：按顺序跑；第一项拿到运行记录路径（参数没给，引擎从上下文给）；第一项失败第二项不跑
        demo, d = setup(tmp / 'w1')
        for f in tmp.glob('table/ran_*'):
            f.unlink()
        two = stp('提交', spend='是', commands=[{'command': 'ctx_echo', 'args': {'job': 'job-aaa'}},
                                                 {'command': 'mark_run', 'args': {'job': 'job-aaa'}}])
        c = client([plan_reply(), nx(step=two), acc(), *finish_replies()])
        s = drive(demo, c, humans=[AGREE])
        check_ok(s)
        check(names(s)[:5] == ['规划', '调度', '花钱确认', '依次执行命令', '依次执行命令'] and '执行' not in names(s),
              f'(17) 两条命令由机器人依次执行，没调执行卡（{names(s)}）')
        outs = node_results(s, '依次执行命令')
        run_path = str(Path(s['run']).resolve())
        got = outs[0]['data']
        check(str(Path(got['trace']).resolve()) == run_path and got['exists'] and got['has_approval'],
              f'(17) 第一项 trace 参数没写，引擎给了当前运行记录路径，且文件里已有人的同意（{got} {run_path}）')
        check((tmp / 'table' / 'ran_mark_job-aaa').exists() and outs[1]['状态'] == '成功', '(17) 第二项也执行了')
        r = by_name(demo, s, '提交')[0]
        check(r['state'] == '通过' and r['executed'] == '是' and r['executor'] == 'cmds:ctx_echo…'
              and [x['command'] for x in r['cmd_results']] == ['ctx_echo', 'mark_run'], f'(17) 记录：通过、逐项结果（{r}）')
        # 调度显式给了 trace 就以给的为准
        demo, d = setup(tmp / 'w1b')
        one = stp('提交', spend='是', commands=[{'command': 'ctx_echo', 'args': {'job': 'job-bbb', 'trace': '/nonexistent/x.json'}}])
        c = client([plan_reply(), nx(step=one), acc(), *finish_replies()])
        s = drive(demo, c, humans=[AGREE])
        check(node_results(s, '依次执行命令')[0]['data']['trace'] == '/nonexistent/x.json', '(17) 显式给的 trace 不被上下文覆盖')

        demo, d = setup(tmp / 'w2')
        bad = stp('提交', spend='是', commands=[{'command': 'say_note', 'args': {'text': 'failnote', 'pattern': 'x'}},
                                                 {'command': 'mark_run', 'args': {'job': 'job-ccc'}}])
        c = client([plan_reply(), nx(step=bad), nx('完成', conclusion=concl()), acc(), ledger(), REPORT])
        s = drive(demo, c, humans=[AGREE])
        check(names(s).count('依次执行命令') == 1 and not (tmp / 'table' / 'ran_mark_job-ccc').exists(),
              f'(17) 第一项失败就停在那一项，第二项没执行（{names(s)}）')
        r = by_name(demo, s, '提交')[0]
        check(r['state'] == '没过' and 'say_note' in ' '.join(r['problems'] if isinstance(r['problems'], list) else [r['problems']])
              and [x['command'] for x in r['cmd_results']] == ['say_note'], f'(17) 记没过，问题里是失败的那条命令（{r}）')

        # 17b. 单个 step.command 照旧；commands 和 command 都没有仍是没过并卡住
        demo, d = setup(tmp / 'w3')
        c = client([plan_reply(), nx(step=cmd_step('单条', 'good')), acc(), *finish_replies()])
        s = drive(demo, c, humans=[AGREE])
        check_ok(s)
        check(by_name(demo, s, '单条')[0]['executor'] == 'cmd:say_note' and names(s).count('命令执行') == 1, '(17b) 单条 command 仍走原节点')

        # 18. 入口默认格式：都是 workflow_demo/formats 下真有的；task_next 字段齐；v6 流程用到的字段这几个格式都有
        fmt_dir = ROOT / 'workflow_demo' / 'formats'
        zs = (ROOT / 'workflow_demo' / 'run_task_v6.zs').read_text(encoding='utf-8')
        import re as _re
        defaults = dict(_re.findall(r'设 (\w+_fmt) = \{\w+_fmt 或 (\w+)\}', zs))
        check(defaults == {'plan_fmt': 'exp_plan', 'next_fmt': 'task_next', 'step_fmt': 'exp_step', 'spend_fmt': 'exp_spend_v4',
                           'ledger_fmt': 'exp_ledger', 'accept_fmt': 'accept_check', 'note_fmt': 'record_note'}, f'(18) 默认格式（{defaults}）')
        loaded = {k: json.loads((fmt_dir / f'{v}.json').read_text(encoding='utf-8')) for k, v in defaults.items()}
        nxt = loaded['next_fmt']['properties']
        check({'action', 'complexity', 'verify', 'why', 'progress', 'question', 'conclusion', 'step'} <= set(nxt), f'(18) task_next 顶层字段（{sorted(nxt)}）')
        check(set(nxt['conclusion']['properties']) == {'说明', '出处步号', '出处文件'}, '(18) conclusion 三个字段')
        check({'name', 'type', 'detail', 'inputs', 'outputs', 'acceptance', 'agent', 'spend', 'estimate', 'command', 'args', 'commands'}
              <= set(nxt['step']['properties']), '(18) step 字段')
        check(set(nxt['action']['enum']) == {'派活', '问人', '完成', '上报'}, '(18) action 四种')
        check({'id', 'summary', 'steps'} <= set(loaded['plan_fmt']['properties']), '(18) plan 格式有 id / summary / steps')
        check({'status', 'summary'} <= set(loaded['step_fmt']['properties']), '(18) step 格式有 status / summary')
        check({'decide', 'note'} <= set(loaded['spend_fmt']['properties']), '(18) spend 格式有 decide / note')
        check({'decide', 'summary', 'task', 'question', '把握'} <= set(loaded['accept_fmt']['properties']), '(18) 验收格式字段')
        from tools import wf_submit
        nf = wf_submit.load_format(str(ROOT / 'workflow_demo'), 'task_next')
        okx = nx(step=stp('甲', spend='是', commands=[{'command': 'a_b', 'args': {'job': 'x'}}]))
        check(wf_submit.validate(nf, okx) == [] and wf_submit.validate(nf, nx('完成', conclusion=concl())) == []
              and wf_submit.validate(nf, {'action': '派活', 'why': 'x', 'progress': 'y'}) != [], '(18) task_next 能校验调度的回复')

        # 不碰真实的 exprun 状态目录
        after = sorted(p.name for p in real_state.iterdir()) if real_state.is_dir() else None
        check(after == real_before, '没有碰 data/tmp/exprun_state')
        print('test_wf_task_v6：全部通过')
    finally:
        for k, v in old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == '__main__':
    run()
