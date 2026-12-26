import sys as _sys, pathlib as _pl
_sys.path.insert(0, str(_pl.Path(__file__).resolve().parents[2]))  # 项目根，run_all 不设 PYTHONPATH
"""编排里「指令」的命令名、「格式」的格式名可以写变量，引擎有当前步号变量 _step。

覆盖：指令 {变量} 命令名（正常、展开为空报错、展开成非法名报错、流程没权限的写命令仍被拦）/ 指令 {对象} 整体当参数
（dict 按键值展开、不是 dict 报错、和写出的参数重名报错、值里的花括号原样不再展开）/ 格式 {变量}（正常、空、非法名报错）/
_step 等于刚完成节点的步号（含失败的命令），回放（暂停后继续）时一致 / 字面写法照旧。"""
import json
import shutil
import tempfile
from pathlib import Path

from dsl.client import ScriptClient
from tools import workflow_ctl as wc
from tools.dsl import DSLEngine

ROOT = Path(__file__).resolve().parents[2]


def check(cond, msg):
    if not cond:
        raise AssertionError(msg)
    print('  ✓', msg)


def make_demo(tmp):
    dst = tmp / 'workflow_demo'
    shutil.copytree(ROOT / 'workflow_demo', dst,
                    ignore=shutil.ignore_patterns('runs', 'work', '*.bak-*', '__pycache__'))
    (dst / 'formats' / 'tiny_fmt.json').write_text(json.dumps(
        {'type': 'object', 'required': ['ok'], 'properties': {'ok': {'type': 'string'}}}), encoding='utf-8')
    return dst


def run_flow(demo, wf, zs_vars='', replies=()):
    shutil.rmtree(demo / 'runs', ignore_errors=True)
    (demo / 't.wf').write_text(wf, encoding='utf-8')
    (demo / 't.zs').write_text('用包 workflow\n' + zs_vars + '编排执行 t.wf\n', encoding='utf-8')
    client = ScriptClient(list(replies))
    client.offline = True
    engine = DSLEngine(client=client, workdir=demo, verbs_root=ROOT / 'verbs', verbose=False)
    error = None
    try:
        engine.run_file('t.zs')
    except Exception as e:      # noqa: BLE001
        error = e
    files = sorted((demo / 'runs').glob('*.json'))
    trace = json.loads(files[-1].read_text(encoding='utf-8')) if files else None
    return engine, client, trace, error


def tasks(trace):
    return [e for e in trace['events'] if e['type'] == 'task']


def run():
    (ROOT / 'data/tmp').mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(dir=ROOT / 'data/tmp'))
    try:
        demo = make_demo(tmp)

        # 1. 指令 {变量} 命令名 + 参数：和字面写法结果一致
        lit = '步\n    指令 count_lines path=tools limit=3\n    记录 c\n'
        _, _, t0, err = run_flow(demo, lit)
        check(err is None and t0['status'] == 'done', f'(1) 字面写法照旧：{err}')
        lit_res = tasks(t0)[0]['result']
        wf = '步\n    指令 {cmd} path=tools limit={n}\n    记录 c\n'
        _, client, t, err = run_flow(demo, wf, '设 cmd = count_lines\n设 n = 3\n')
        check(err is None and t['status'] == 'done' and client.calls == [], f'(1) 命令名写变量：跑完、没调模型：{err}')
        e = tasks(t)[0]
        check(e['role'] == 'ROBOT' and e['command'] == {'name': 'count_lines', 'args': {'path': 'tools', 'limit': '{n}'}},
              f'(1) 记录里的命令名是展开后的字面名：{e.get("command")}')
        check(e['result']['结果'] == lit_res['结果'] and e['result']['command'] == 'count_lines',
              '(1) 结果和字面写法一样')

        # 1b. 命令名从记录里取（{cur.0.command}）
        wf = '存储 cur name=nm command=cm\n步\n    指令 {cur.0.command} path=tools limit=3\n    记录 c\n'
        _, _, t, err = run_flow(demo, wf, '设 nm = x\n设 cm = count_lines\n')
        check(err is None and tasks(t)[0]['command']['name'] == 'count_lines', f'(1b) {{cur.0.command}} 从记录里取命令名：{err}')

        # 2. 展开为空 / 展开成非法名 → 报错并写明变量和值
        bad_cases = (('设 cmd = \n', '空'), ('', '没设'), ('设 cmd = Count_Lines\n', '大写'),
                     ('设 cmd = ../x\n', '路径'), ('设 cmd = a-b\n', '连字符'))
        for zs, what in bad_cases:
            _, _, t, err = run_flow(demo, '步\n    指令 {cmd} path=tools\n    记录 c\n', zs)
            check(err is not None and '{cmd}' in str(err) and '展开成' in str(err) and t['status'] == 'error',
                  f'(2) 命令名{what}：报错写明 {{cmd}} 展开成什么（{err}）')

        # 3. 权限照旧：流程没权限的写命令（推送）、不存在的命令都被拦在命令表那一层
        for name, word in (('git_push', '没有权限'), ('no_such_cmd', '不在命令表')):
            _, _, t, err = run_flow(demo, '步\n    指令 {cmd}\n    记录 c\n', f'设 cmd = {name}\n')
            check(err is not None and word in str(err) and t['status'] == 'error', f'(3) {name} 经变量也被拦：{err}')
        _, _, t, err = run_flow(demo, '步\n    指令 {cmd} limit=x\n    记录 c\n', '设 cmd = count_lines\n')
        check(err is not None and '被拒' in str(err), f'(3) 参数校验照旧（缺必填 / 类型不对）：{err}')

        # 4. 对象整体当参数
        wf = ('存储 cur name=nm command=cm args=ag\n'
              '步\n    指令 {cur.0.command} {cur.0.args}\n    记录 c\n')
        _, _, t, err = run_flow(demo, wf, '设 nm = x\n设 cm = count_lines\n设 ag = {"path": "tools", "limit": 3}\n')
        check(err is None and tasks(t)[0]['result']['args'] == {'path': 'tools', 'limit': 3}
              and tasks(t)[0]['result']['状态'] == '成功',
              f'(4) dict 按键值展开成参数：{err or tasks(t)[0]["result"]["args"]}')
        check(tasks(t)[0]['command']['args'] == {'path': 'tools', 'limit': 3}, '(4) 记录里的指令参数是展开后的')
        # 对象 + 写出来的参数混用；重名报错
        wf = '步\n    指令 count_lines {ag} limit=2\n    记录 c\n'
        _, _, t, err = run_flow(demo, wf, '设 ag = {"path": "tools"}\n')
        check(err is None and tasks(t)[0]['result']['args'] == {'path': 'tools', 'limit': 2}, f'(4) 对象可以和 键=值 混用：{err}')
        _, _, t, err = run_flow(demo, wf, '设 ag = {"path": "tools", "limit": 5}\n')
        check(err is not None and '写了两次' in str(err), f'(4) 对象里的键和写出的参数重名报错：{err}')
        # 不是 dict：字符串、列表、没值
        for zs, what in (('设 ag = tools\n', '字符串'), ('设 ag = ["a"]\n', '列表'), ('', '没设')):
            _, _, t, err = run_flow(demo, '步\n    指令 count_lines {ag}\n    记录 c\n', zs)
            check(err is not None and '必须是对象' in str(err) and t['status'] == 'error', f'(4) 不是 dict（{what}）报错：{err}')
        # 对象里的值带花括号：原样交给命令，不再当变量展开
        wf = '步\n    指令 count_lines {ag}\n    记录 c\n'
        _, _, t, err = run_flow(demo, wf, '设 ag = {"path": "tools", "limit": 1, "extra": "{x}"}\n')
        check(err is not None and '被拒' in str(err) and '没有值' not in str(err),
              f'(4) 对象里的 {{x}} 不被展开（命令表因多余参数 extra 拒绝，而不是变量没值）：{err}')

        # 5. 格式 {变量}
        wf = '问\n    任务 回答\n    角色 ENGINEER\n    格式 {f}\n    记录 a\n'
        reply = {'ok': 'yes'}
        PRE = '设 project = demo\n'
        _, client, t, err = run_flow(demo, wf, PRE + '设 f = tiny_fmt\n', [reply])
        check(err is None and tasks(t)[0]['result'] == reply and tasks(t)[0].get('format') == 'tiny_fmt',
              f'(5) 格式名写变量：加载并校验：{err}')
        _, _, t, err = run_flow(demo, wf.replace('{f}', 'tiny_fmt'), PRE, [reply])
        check(err is None and tasks(t)[0].get('format') == 'tiny_fmt', f'(5) 字面格式名照旧：{err}')
        for zs, word in (('设 f = \n', '展开成空'), ('', '展开成空'), ('设 f = ../x\n', '格式名无效'),
                         ('设 f = a-b\n', '格式名无效'), ('设 f = no_such_fmt\n', '没有格式文件')):
            _, _, t, err = run_flow(demo, wf, PRE + zs, [reply])
            check(err is not None and word in str(err), f'(5) 格式名 {zs.strip() or "没设"}：报错 {word}：{err}')
        _, _, t, err = run_flow(demo, wf.replace('{f}', 'pre_{f}'), PRE + '设 f = tiny_fmt\n', [reply])
        check(err is not None, f'(5) 前缀拼接展开后名字不存在也报错：{err}')

        # 6. _step：每个节点执行后等于它的步号（失败的命令也算）
        wf = ('甲\n    指令 count_lines path=tools limit=1\n    记录 a\n'
              '存储 seen step=_step\n'
              '乙\n    指令 count_lines path=no_such_dir_zz limit=1\n    记录 b\n'
              '存储 seen step=_step\n'
              '丙\n    指令 count_lines path=tools limit={_step}\n    记录 c\n'
              '存储 seen step=_step\n')
        engine, _, t, err = run_flow(demo, wf)
        check(err is None, f'(6) 跑完：{err}')
        steps = [e['step'] for e in tasks(t)]
        check(steps == [1, 2, 3], f'(6) 步号 1 2 3（{steps}）')
        check([x['step'] for x in engine.vars['seen']] == [1, 2, 3], f'(6) _step 依次是刚完成节点的步号（{engine.vars["seen"]}）')
        check(tasks(t)[1]['result']['状态'] == '失败', '(6) 乙是失败的命令，_step 也更新了')
        check(tasks(t)[2]['result']['args']['limit'] == 2, f'(6) 节点参数里 {{_step}} 是上一个完成节点的步号 2（{tasks(t)[2]["result"]["args"]}）')

        # 7. 回放一致：中间停在 HUMAN 节点，交结果后重新跑，前面的节点回放，_step 照样对
        wf = ('甲\n    指令 count_lines path=tools limit=1\n    记录 a\n'
              '乙\n    指令 count_lines path=tools limit={_step}\n    记录 b\n'
              '问人\n    任务 请回答\n    角色 HUMAN\n    格式 tiny_fmt\n    记录 h\n'
              '丁\n    指令 count_lines path=tools limit={_step}\n    记录 d\n')
        (demo / 'rp.wf').write_text(wf, encoding='utf-8')
        (demo / 'rp.zs').write_text('用包 workflow\n编排执行 rp.wf\n', encoding='utf-8')
        client = ScriptClient([])
        client.offline = True
        s = wc.start(demo, entry='rp.zs', mode='auto', wait=True, client=client)
        check(s['status'] == 'waiting' and s['pending']['name'] == '问人', f'(7) 停在 HUMAN 节点（{s["status"]} {s.get("error")}）')
        first = {x['name']: x for x in wc.status(s['run'], detail=True)['steps'] if 'result' in x}
        check(first['乙']['result']['args']['limit'] == 1, f'(7) 第一次跑：乙里 _step=1（{first["乙"]["result"]["args"]}）')
        s = wc.submit(s['run'], {'ok': 'yes'}, wait=True, client=client)
        check(s['status'] == 'done', f'(7) 交结果后跑完（{s["status"]} {s.get("error")}）')
        after = {x['name']: x for x in wc.status(s['run'], detail=True)['steps'] if 'result' in x}
        check(after['乙']['result']['args']['limit'] == 1, f'(7) 回放时乙的 _step 还是 1（{after["乙"]["result"]["args"]}）')
        check(after['丁']['result']['args']['limit'] == 3, f'(7) 继续往下：HUMAN 节点（第 3 步）完成后 _step=3（{after["丁"]["result"]["args"]}）')
        check([x['step'] for x in tasks(json.loads(Path(s['run']).read_text(encoding='utf-8')))
               if x.get('status') in ('ok', None) and 'result' in x][:4] == [1, 2, 3, 4], '(7) 步号连续 1 2 3 4')

        print('test_wf_var_names：全部通过')
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == '__main__':
    run()
