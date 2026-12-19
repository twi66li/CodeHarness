'use strict';
const $ = id => document.getElementById(id);
const icons = {
  queue:'M9 5h12M9 12h12M9 19h12M3 4h2v2H3zM3 11h2v2H3zM3 18h2v2H3z',
  down:'M12 4v16m-7-7 7 7 7-7',
  plug:'M9 3v5m6-5v5M6 8h12v4a6 6 0 0 1-12 0V8Zm6 10v3',
  layers:'m12 3 10 5-10 5L2 8zM2 12l10 5 10-5M2 16l10 5 10-5',
  book:'M12 6Q7 3 2 5v14q5-2 10 1 5-3 10-1V5q-5-2-10 1v14',
  plan:'M3 6l1.5 1.5L7 4M10 6h11M3 12l1.5 1.5L7 10M10 12h11M3 18l1.5 1.5L7 16M10 18h11',
  panel:'M3 4h18v16H3zM9 4v16',side:'M3 4h18v16H3zM15 4v16',
  folder:'M3 6a1 1 0 0 1 1-1h5l2 2h9a1 1 0 0 1 1 1v10a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1z',
  plus:'M12 4v16M4 12h16',search:'M17 10a7 7 0 1 1-14 0 7 7 0 0 1 14 0ZM15 15l6 6',
  archive:'M3 4h18v4H3zM5 8v12h14V8M10 12h4',cube:'M12 2 3 7v10l9 5 9-5V7zM3 7l9 5 9-5M12 12v10',
  chat:'M20 15a3 3 0 0 1-3 3H9l-5 3v-5a3 3 0 0 1-1-2V7a3 3 0 0 1 3-3h12a3 3 0 0 1 3 3v7z',
  branch:'M6 3v12m3 3a3 3 0 1 1-6 0 3 3 0 1 1 6 0Zm12-12a3 3 0 1 1-6 0 3 3 0 1 1 6 0ZM18 9c0 6-9 2-11 6',
  history:'M3 4v6h6M3 10a9 9 0 1 1 1 7M12 7v5l3 2',
  more:'M5 12h.1M12 12h.1M19 12h.1',pen:'m4 16 12-12 4 4L8 20H4zM14 6l4 4',
  prev:'M5 5v14m14-14L8 12l11 7z',next:'M19 5v14M5 5l11 7-11 7z',play:'m7 4 12 8-12 8z',
  pause:'M8 5v14m8-14v14',stop:'M6 6h12v12H6z',up:'M12 20V4m-7 7 7-7 7 7',
  activity:'M2 12h5l3-8 4 16 3-8h5',close:'m6 6 12 12M6 18 18 6',
  code:'m7 7-5 5 5 5M17 7l5 5-5 5M14 4l-4 16',arrow:'m9 6 6 6-6 6',
  file:'M5 3h9l5 5v13H5zM14 3v6h5M9 13h6M9 17h5',check:'m4 12 5 5L20 6',
  terminal:'M3 4h18v16H3zM7 9l3 3-3 3m6 0h4',shield:'M12 2 4 5v6c0 5 4 9 8 11 4-2 8-6 8-11V5zM9 12l2 2 4-5',
  usage:'M4 19V9m5 10V4m5 15v-7m5 7V7',time:'M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0ZM12 7v5l4 2',
  test:'M9 3h6m-5 0v7l-6 9a1 1 0 0 0 1 2h14a1 1 0 0 0 1-2l-6-9V3M8 15h8',
  restore:'M4 10a8 8 0 1 1 1 7M4 4v6h6',dot:'M12 12h.1'
};
function icon(name) {
  return '<svg aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="'+
    (['more','dot'].includes(name)?4:1.75)+'" stroke-linecap="round" stroke-linejoin="round"><path d="'+
    (icons[name]||icons.code)+'"/></svg>';
}
document.querySelectorAll('[data-icon]').forEach(e => e.innerHTML=icon(e.dataset.icon));
const esc = v => String(v ?? '').replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('>','&gt;').replaceAll('"','&quot;');
const labels = {verified:'验证通过',unverified:'未验证',completed:'已完成',running:'运行中',cancelled:'已停止',
  error:'出错',interrupted:'已中断',budget_exhausted:'预算耗尽',timeout:'超时',stalled:'停滞',created:'新建'};
const tools = {delegate:'委派调查',read_file:'读取文件',run_tests:'运行测试',edit_file:'编辑文件',apply_patch:'应用补丁',
  write_file:'写入文件',search:'搜索代码',find_references:'查找引用',outline_file:'查看大纲',read_symbol:'读取符号',
  git_status:'查看 Git 状态',git_diff:'查看差异',list_files:'列出文件',bash:'执行命令'};
const notices = {model_error:'模型错误',model_truncated:'模型输出截断',model_retry:'重试请求',context_compacted:'压缩上下文',
  model_switch:'切换模型',tool_stall_warning:'工具重复调用',workspace_warning:'工作区提醒'};
const fmt = n => Number(n||0).toLocaleString('zh-CN');
const time = date => new Date(date).toLocaleTimeString('zh-CN',{hour:'2-digit',minute:'2-digit',hour12:false});
function when(date) {
  const d = new Date(date), now = new Date();
  return d.toDateString()===now.toDateString()?time(date):(d.getMonth()+1)+'/'+d.getDate();
}
let state, sid, session, archived=false, replaying=false, cursor=0, timer, follow=false, saving=false;
let toastTimer, version=0, runningTimer;
const current = () => state?.sessions.find(s => s.id===sid);
const drafts = new Map();
function toast(text) {
  if($('queue').open) {$('queueError').textContent=text;return;}
  if($('plugins').open) {$('pluginsStatus').textContent=text;return;}
  if($('manage').open) {$('manageStatus').textContent=text;return;}
  $('toast').textContent=text;
  $('toast').hidden=false;
  clearTimeout(toastTimer);
  toastTimer=setTimeout(()=>$('toast').hidden=true,5000);
}
async function api(url, body) {
  const res=await fetch('/api/'+url,{method:body?'POST':'GET',headers:{'Content-Type':'application/json','X-CodeHarness':'1'},
    body:body?JSON.stringify(body):undefined});
  const data=await res.json();
  if (!res.ok) throw Error(data.error || '请求失败');
  return data;
}
function run(fn) {
  return async e=>{try {await fn(e);} catch(err) {toast(err.message);}};
}
function drawer(which) {
  const mode=document.body.dataset.drawer===which?'':which;
  document.body.dataset.drawer=mode;
  $('backdrop').hidden=!mode;
}
$('navToggle').onclick=()=>innerWidth<=760?drawer('nav'):document.body.classList.toggle('noNav');
$('inspectToggle').onclick=()=>innerWidth<=1080?drawer('info'):document.body.classList.toggle('noInfo');
$('backdrop').onclick=$('closeAside').onclick=()=>drawer('');
window.onresize=()=>drawer('');
function list() {
  const query=$('query').value.toLowerCase().trim();
  $('groupName').textContent=archived?'已归档':'最近会话';
  $('archiveList').innerHTML=icon(archived?'restore':'archive');
  $('archiveList').title=archived?'返回最近会话':'查看已归档会话';
  const roots=state.sessions.filter(s=>!s.parent_id && s.archived===archived);
  const found=roots.filter(s=>(s.title+' '+s.id+' '+s.model).toLowerCase().includes(query));
  const ordered=[];
  function branch(s,depth) {
    ordered.push([s,depth]);
    found.filter(t=>t.origin===s.id).forEach(t=>branch(t,depth+1));
  }
  found.filter(s=>!found.some(t=>t.id===s.origin)).forEach(s=>branch(s,0));
  $('sessions').innerHTML=ordered.map(([s,d])=>
    '<button class="session '+(s.id===sid||s.id===current()?.parent_id?'selected ':'')+(d?'nested':'')+'" data-session="'+esc(s.id)+'" title="'+esc(s.title)+'">'+
    icon(s.origin?'branch':'chat')+'<span>'+esc(s.title)+'</span><small>'+when(s.updated_at)+'</small></button>').join('')||
    '<p class="note">'+(query?'没有匹配的会话':archived?'还没有归档的会话':'暂无会话')+'</p>';
}
$('query').oninput=()=>state&&list();
$('archiveList').onclick=()=>{archived=!archived;list();};
function badge(status) {
  const tone=['verified','completed'].includes(status)?'ok':status==='running'?'accent':'warn';
  return '<span class="badge '+tone+'">'+esc(labels[status]||status)+'</span>';
}
function toolbar() {
  const s=current(), job=state.job, busy=job.running, own=busy&&(job.id===sid||follow);
  $('title').textContent=s?.title||'新建会话';
  $('title').title=$('title').textContent;
  $('status').innerHTML=replaying&&cursor<session.steps.length?'<span class="badge accent">回放中</span>':s?badge(s.status):'';
  $('more').hidden=!s||!!s.parent_id;
  $('more').disabled=busy;
  $('fork').hidden=!s||!!s.parent_id||!s.local;
  $('fork').disabled=busy||s?.status==='running'||(replaying&&!session.steps.slice(0,cursor).some(t=>t.kind==='assistant'));
  $('parent').hidden=!s?.parent_id&&!s?.origin;
  $('parent').innerHTML=icon('branch')+(s?.parent_id?'返回主任务':'来源会话');
  $('parent').dataset.session=s?.parent_id||s?.origin||'';
  $('archive').innerHTML=icon(s?.archived?'restore':'archive')+(s?.archived?'恢复会话':'归档会话');
  $('chat').classList.toggle('active',!replaying);
  $('replay').classList.toggle('active',replaying);
  $('replay').disabled=!session?.steps.length||own||(busy&&s?.root_id===job.id);
  $('pluginsOpen').disabled=busy||replaying;
  const off=state.disabled||[];
  $('contextOpen').hidden=$('memoryOpen').hidden=!!s?.parent_id;
  const unavailable=busy||replaying||!!s?.archived||
    (s&&!s.local)||s?.status==='running';
  $('contextOpen').disabled=unavailable||off.includes('context');
  $('memoryOpen').disabled=unavailable||off.includes('memory');
  $('player').hidden=!replaying;
  $('composer').hidden=replaying;
  $('analysisTools').hidden=replaying;
  const command=$('prompt').value.trim().split(/\s+/)[0].toLowerCase();
  for(const btn of $('analysisTools').querySelectorAll('button')) {
    btn.disabled=busy||off.includes(btn.id)||(!state.model&&btn.id==='review');
    btn.classList.toggle('chosen',command==='/'+btn.id);
  }
  const reason=s?.parent_id?'子任务仅支持查看，请返回主任务继续。':s&&!s.local?'该记录来自其他工作区，可查看或回放。':
    s?.archived?'恢复归档后可继续对话。':
    busy&&!own?'另一个任务正在执行。':'';
  const offline=!state.model&&!['/impact','/test','/plan','/context','/compact','/memory','/pin','/remember','/mcp'].includes(command);
  const executing=/^\/test\s+run(?:\s|$)/i.test($('prompt').value.trim());
  const disabled=off.includes(({"/compact":"context","/remember":"memory","/pin":"memory"})[command]||command.slice(1))&&command.startsWith('/');
  const blocked=disabled||(executing&&!state.execute);
  const help={
    '/mcp':'发送后在本机调用已授权的工具，参数使用 JSON。单独发送 /mcp 查看可用工具。',
    '/review':'将已跟踪的变更交给模型复核，可追加文件或目录路径。',
    '/impact':'本地分析 Python 变更，可追加文件路径。不调用模型，不执行测试。',
    '/plan':(state.model?'输入目标自动拆解。':'')+'手动规划请在目标下方每行写一步，单独发送 /plan 查看进度。',
    '/test':executing?'将执行项目代码，首次失败后停止。':'预览相关测试，也可指定路径，如 /test pytest tests/test_cart.py。'
  };
  $('hint').textContent=reason||(disabled?'插件已停用，可在插件中心重新启用。':blocked?'执行已关闭。请使用 --allow-exec 启动工作台。':
    offline?'未配置模型，可用影响分析、自动测试和手动计划。':help[command]||'');
  $('hint').hidden=replaying||!$('hint').textContent;
  $('prompt').disabled=!!reason;
  $('send').disabled=saving||!!reason||job.stopping&&own||(!own&&(blocked||offline||!$('prompt').value.trim()));
  document.querySelectorAll('[data-step],[data-run-tests]').forEach(el=>
    el.disabled=busy||saving||!!reason||off.includes(el.hasAttribute('data-step')?'plan':'test'));
  $('send').innerHTML=icon(own?'stop':'up');
  $('send').title=own?'停止当前任务':'发送任务';
  $('send').classList.toggle('stopping',own);
  $('permissions').innerHTML=icon('shield')+(state.write?'可写入':'禁止写入')+' · '+(state.execute?'可执行':'禁止执行');
  $('live').textContent=own?(job.stopping?'正在停止，等待当前操作结束…':job.text||'正在处理…'):'';
}
function delta(text) {
  return '<pre class="diff">'+text.split('\n').map(line=>'<span class="'+
    (line.startsWith('+')?'added':line.startsWith('-')?'removed':'')+'">'+esc(line)+'</span>').join('')+'</pre>';
}
function tool(step) {
  const name=step.name, done=step.kind==='tool_finished';
  const ok=step.ok&&step.passed!==false;
  const glyph=({edit_file:'pen',write_file:'pen',delegate:'branch',read_file:'file',run_tests:'terminal',search:'search'})[name]||'code';
  const target=step.path||name;
  const extra=step.child?'<button class="link" data-session="'+esc(step.child)+'">查看子任务 '+icon('arrow')+'</button>':'';
  return '<details class="tool" data-event="'+step.id+'"><summary><i>'+icon(glyph)+'</i><strong>'+esc(tools[name]||name)+'</strong><code>'+
    esc(target)+'</code><small>'+(step.duration!=null?step.duration+' ms':'')+'</small><span class="'+(done?ok?'good':'bad':'')+'">'+
    icon(done?ok?'check':'close':'time')+'</span>'+icon('arrow')+'</summary><div class="detail">'+
    (step.diff?delta(step.diff):'<pre>'+esc(done?step.details:'尚无执行结果')+'</pre>')+(step.truncated?'<small>仅展示部分输出</small>':'')+extra+'</div></details>';
}
function rich(text) {
  return esc(text).replace(/\x60\x60\x60(?:[\w-]*\n)?([\s\S]*?)\x60\x60\x60|\x60([^\n\x60]+)\x60|\*\*([^*\n]+)\*\*/g,
    (_,block,inline,bold)=>block!=null?'<pre>'+block+'</pre>':inline?'<code>'+inline+'</code>':'<b>'+bold+'</b>');
}
function planCard(step,active) {
  const a=step.analysis;
  if(!a.items) return '<div class="reply">'+esc(step.text)+'</div>';
  const done=a.items.filter(i=>i.state==='done').length, labels={todo:'待办',start:'进行中',done:'已完成'};
  const rows=a.items.map((item,i)=>{
    const title=esc(item.title);
    const status=active&&!replaying?'<select data-step="'+(i+1)+'" aria-label="步骤 '+(i+1)+' 状态">'+
      Object.entries(labels).map(([key,name])=>'<option value="'+key+'" '+(item.state===key?'selected':'')+'>'+name+'</option>').join('')+'</select>':
      '<small>'+esc(labels[item.state])+'</small>';
    return '<div class="planStep '+esc(item.state)+'"><b>'+(item.state==='done'?icon('check'):i+1)+'</b><span>'+title+'</span>'+status+'</div>';
  }).join('');
  return '<article class="analysis planCard"><h3>'+icon('plan')+esc(a.goal)+'<small>'+done+' / '+a.items.length+
    ' 完成</small></h3><progress aria-label="计划进度" value="'+done+'" max="'+a.items.length+'"></progress>'+rows+'</article>';
}
function testCard(step) {
  const a=step.analysis;
  const list=a.targets.map((path,i)=>{
    const state=a.results[i]?.status;
    const label={passed:'通过',failed:'失败',stale:'已失效'}[state]||'未运行';
    return '<div class="target"><code>'+esc(path)+'</code><small class="'+(state?state==='passed'?'good':'bad':'')+'">'+label+'</small></div>';
  }).join('');
  let action='';
  if(!a.execute&&a.targets.length&&!replaying) action=state.execute?
    '<button class="primary" data-run-tests="'+step.id+'">'+icon('play')+'运行测试</button>':
    '<small>执行已关闭。使用 --allow-exec 启动工作台后可运行。</small>';
  return '<article class="analysis testCard"><h3>'+icon('test')+(a.execute?'测试结果':'测试范围')+'<small>'+
    esc(a.runner)+' · '+a.targets.length+' 个目标</small></h3>'+list+
    (a.status!=='completed'||!a.targets.length?'<pre>'+esc(step.text)+'</pre>':'')+
    (a.note?'<small>'+esc(a.note)+'</small>':'')+action+'</article>';
}
function analysisCard(step,latestPlan) {
  if(step.analysis.type==='plan') return planCard(step,step===latestPlan);
  if(step.analysis.type==='test') return testCard(step);
  const a=step.analysis, review=a.type==='review', done=a.status==='completed';
  let content='<h3>'+icon(review?'shield':'branch')+(review?'代码审查':'影响分析')+
    '<small>'+(review?fmt(a.usage.requests)+' 次模型请求':'本地 AST')+'</small></h3>';
  if(a.files.length) content+='<div class="paths">'+a.files.map(esc).join(' · ')+'</div>';
  if(!done||!a.files.length) content+='<p>'+esc(step.text)+'</p>';
  if(review) {
    if(done&&a.files.length&&!a.findings.length) content+='<p>本次未发现经模型复核确认的新增缺陷。</p>';
    a.findings.forEach((f,i)=>{
      const severity={high:'高',medium:'中',low:'低'}[f.severity];
      content+='<div class="finding"><b class="severity '+esc(f.severity)+'">'+esc(severity)+'风险</b><code>'+
        esc(f.file)+':'+esc(f.line)+'</code><p>'+esc(f.issue)+'</p><details data-event="finding'+step.id+'-'+i+
        '"><summary>查看变更片段'+icon('arrow')+'</summary>'+delta(f.diff)+'</details></div>';
    });
    content+='<div class="checks">'+a.sessions.map((id,i)=>'<button class="link" data-session="'+esc(id)+'">'+
      (i?'复核 '+i:'查看调查')+icon('arrow')+'</button>').join('')+'</div>';
  } else if(done&&a.files.length) {
    content+='<p>相关符号　<code>'+esc(a.symbols.join(' · ')||'未定位')+'</code></p>';
    content+=a.calls.map(c=>'<div class="callsite"><small>'+(c.depth===1?'直接':'间接')+'</small><code>'+
      esc(c.file)+':'+esc(c.line)+'</code><div>'+esc(c.caller)+' → '+esc(c.callee)+'</div></div>').join('')||
      '<p>未定位到静态调用方。</p>';
    content+='<h3>'+icon('test')+'建议测试 · '+a.tests.length+'</h3><div class="paths">'+(a.tests.slice(0,30).map(esc).join('<br>')||'未定位')+'</div>';
  }
  return '<article class="analysis">'+content+'<small>'+esc(a.note)+'</small></article>';
}
function renderChat(steps) {
  let html='', agent=false;
  const latestPlan=steps.findLast(s=>s.analysis?.items);
  for(const s of steps) {
    if(s.kind==='user') {
      html+='<div class="user"><div>'+esc(s.text)+'</div><small>'+time(s.time)+'</small></div>';
      agent=false;
      continue;
    }
    if(!agent) {
      html+='<div class="sender"><span>'+icon('code')+'</span>CodeHarness<small>'+time(s.time)+'</small></div>';
      agent=true;
    }
    if(s.kind==='usage') {
      if(replaying) html+='<div class="event">'+icon('usage')+'模型调用 · 输入 '+fmt(s.input)+' / 输出 '+fmt(s.output)+' Token</div>';
    } else if(s.kind.startsWith('tool_')&&s.name) html+=tool(s);
    else if(notices[s.kind]) html+='<div class="event">'+icon('activity')+esc(notices[s.kind]+' '+s.text)+'</div>';
    else if(s.analysis) html+=analysisCard(s,latestPlan);
    else if(s.text) html+='<div class="reply">'+rich(s.text)+'</div>';
  }
  return html;
}
function agentTree(heading) {
  const agents=session?.agents;
  if(replaying||!agents?.length) return '';
  const children=agents.filter(a=>a.parent_id);
  const waiting=children.some(a=>!a.inherited&&a.status==='running');
  const node=a=>{
    const child=!!a.parent_id;
    const status=!child&&waiting&&a.status==='running'?'<span class="badge accent">等待调查</span>':badge(a.status);
    return '<button class="agentNode'+(child?' child':'')+(a.id===sid?' selected':'')+'" data-session="'+esc(a.id)+'" title="'+esc(a.task)+'">'+
      '<span>'+icon(child?'branch':'cube')+(a.inherited?'来源调查':child?'只读调查':'主任务')+status+'</span>'+
      (a.inherited?'<small>继承自原会话 · 不计入本分支用量</small>':'')+
      '<b>'+esc(a.task||'正在创建会话')+'</b><small>'+fmt(a.requests)+' 次请求 · '+(a.estimated?'≈ ':'')+fmt(a.tokens)+' Token</small>'+
      (a.last_tool?'<small>已完成 '+fmt(a.tools)+' 次工具调用 · 最近 '+esc(tools[a.last_tool]||a.last_tool)+'</small>':'')+'</button>';
  };
  return '<section>'+heading('branch','Agent 协作',agents.length)+agents.map(node).join('')+'</section>';
}
function inspector(steps) {
  const calls=steps.filter(s=>s.kind==='usage');
  const usage=replaying?{input_tokens:calls.reduce((n,s)=>n+s.input,0),output_tokens:calls.reduce((n,s)=>n+s.output,0),
    requests:calls.length,estimated:calls.some(s=>s.estimated)}:session?.usage||{};
  if(replaying) for(const s of steps) {
    if(!s.analysis||s.analysis.inherited) continue;
    for(const key of ['input_tokens','output_tokens','requests']) usage[key]+=s.analysis.usage[key];
    usage.estimated ||= s.analysis.usage.estimated;
  }
  const total=(usage.input_tokens||0)+(usage.output_tokens||0);
  const changes=new Map(), tests=[];
  let verification, status;
  for(const s of steps) {
    if(s.kind==='tool_finished'&&s.name==='run_tests') {
      tests.push(s);
      verification=s.stale?'stale':s.passed?'passed':'failed';
    }
    if(s.kind==='tool_finished'&&s.files) {
      for(const file of s.files) {
        const name=file.path||file;
        changes.set(name,[...(changes.get(name)||[]),s.diff]);
      }
      if(verification) verification='stale';
    }
    if(s.kind==='result') {
      status=s.status;
      verification=s.verification;
      for(const f of s.files) if(!changes.has(f)) changes.set(f,[]);
    }
  }
  const heading=(glyph,name,count)=>'<h3>'+icon(glyph)+name+(count==null?'':'<span>'+count+'</span>')+'</h3>';
  const number=(label,n)=>'<div class="metric">'+label+'<b>'+fmt(n)+'</b></div>';
  const testLabel={failed:'失败',passed:'通过',stale:'待重新验证',not_run:'未运行'};
  const rows=tests.map((s,i)=>'<details data-event="test'+s.id+'"><summary><span class="'+(s.passed?'good':'bad')+'">'+
    icon(s.passed?'check':'close')+'</span>第 '+(i+1)+' 次测试<small>'+esc(s.stale?'已失效':s.passed?'通过':'失败')+'</small>'+icon('arrow')+
    '</summary><pre>'+esc([].concat(s.command||[]).join(' ')+'\n'+s.details)+'</pre></details>').join('');
  const files=[...changes].map(([name,patches])=>{
    const diff=patches.filter(Boolean).join('\n');
    const count=prefix=>diff.split('\n').filter(l=>l.startsWith(prefix)&&!l.startsWith(prefix.repeat(3))).length;
    return '<details data-event="file'+esc(name)+'"><summary>'+icon('file')+'<code title="'+esc(name)+'">'+esc(name)+'</code>'+
      (diff?'<small><b class="good">+'+count('+')+'</b> <b class="bad">−'+count('-')+'</b></small>':'')+icon('arrow')+
      '</summary>'+(diff?delta(diff):'<p>记录仅包含文件名，没有保存文本差异。</p>')+'</details>';
  }).join('');
  const model=current()?.model||state.model;
  const plan=steps.findLast(s=>s.analysis?.items)?.analysis;
  const progress=plan?'<section>'+heading('plan','任务计划',plan.items.filter(i=>i.state==='done').length+' / '+plan.items.length)+
    '<b>'+esc(plan.goal)+'</b><p>'+esc(plan.items.find(i=>i.state==='start')?.title||
    plan.items.find(i=>i.state==='todo')?.title||'全部完成')+'</p></section>':'';
  const scope=replaying?'回放至当前步 · 本会话':current()?.parent_id?'主任务与子任务合计':'含子任务用量';
  return agentTree(heading)+'<section>'+heading('usage','Token 用量')+'<div class="total">'+(usage.estimated?'≈ ':'')+fmt(total)+
    '<small> / '+fmt(state.max_tokens)+'</small></div><progress aria-label="Token 用量" max="'+state.max_tokens+'" value="'+total+'"></progress>'+
    number('输入',usage.input_tokens)+number('输出',usage.output_tokens)+number('模型请求',usage.requests)+
    '<div class="sub">'+scope+'</div></section>'+progress+
    '<section>'+heading('file','文件变更',changes.size)+(files||'<p>暂无文件变更</p>')+'</section>'+
    '<section>'+heading('test','测试结果')+(rows||'<p>暂无测试记录</p>')+
    (tests.length?'<div class="metric">当前验证<b class="'+(verification==='passed'?'good':'')+'">'+esc(testLabel[verification]||'未知')+'</b></div>':'')+'</section>'+
    '<section>'+heading('cube','会话信息')+'<p class="mono">'+esc(model||'未配置模型')+'</p><p class="path">'+
    esc(current()?.workspace||state.workspace)+'</p>'+(status?badge(status):'')+'</section>';
}
function empty() {
  return '<div class="empty"><div class="emblem">'+icon('code')+'</div><h2>今天想处理什么任务？</h2><p>在 '+esc(state.project)+' 中开始新的会话</p>'+
    ['梳理这个项目的目录结构和运行入口','检查当前工作区的 Git 变更','找出与当前改动相关的测试'].map((t,i)=>
    '<button data-fill="'+esc(t)+'">'+icon(['folder','branch','test'][i])+t+icon('arrow')+'</button>').join('')+'</div>';
}
function render(bottom=false) {
  const all=session?.steps||[];
  const steps=replaying?all.slice(0,cursor):all;
  const scroll=$('scroll');
  const sticky=scroll.scrollHeight-scroll.scrollTop-scroll.clientHeight<80;
  const open=new Set([...document.querySelectorAll('details[open]')].map(d=>d.dataset.event));
  $('timeline').innerHTML=steps.length?renderChat(steps):replaying?'<p class="note">点击播放，从第一步开始回放</p>':
    sid||follow?'':empty();
  $('inspector').innerHTML=inspector(steps);
  document.querySelectorAll('details').forEach(d=>{d.open=open.has(d.dataset.event);});
  $('seek').max=all.length;
  $('seek').value=cursor;
  $('position').textContent=cursor+' / '+all.length;
  toolbar();
  if(bottom||sticky) scroll.scrollTop=scroll.scrollHeight;
}
function pause() {
  clearInterval(timer);
  timer=null;
  $('play').innerHTML=icon('play');
  $('play').title='播放';
}
function move(n) {
  cursor=Math.max(0,Math.min(n,session.steps.length));
  if(cursor===session.steps.length) pause();
  render(true);
}
function play() {
  if(timer) return pause();
  if(cursor===session.steps.length) cursor=0;
  $('play').innerHTML=icon('pause');
  $('play').title='暂停';
  timer=setInterval(()=>move(cursor+1),1050*Number($('speed').value));
}
$('play').onclick=play;
$('prev').onclick=()=>{pause();move(cursor-1);};
$('next').onclick=()=>{pause();move(cursor+1);};
$('seek').oninput=()=>{pause();move(Number($('seek').value));};
$('speed').onchange=()=>{if(timer){pause();play();}};
$('chat').onclick=()=>{pause();replaying=false;render(true);};
$('replay').onclick=()=>{pause();replaying=true;move(1);};
async function select(id) {
  const ticket=++version;
  pause();
  drawer('');
  drafts.set(sid,$('prompt').value);
  follow=false;
  const result=id?await api('session?id='+encodeURIComponent(id)):null;
  if(ticket!==version) return;
  sid=id;
  session=result;
  replaying=false;
  cursor=0;
  $('prompt').value=drafts.get(id)||'';
  localStorage.setItem('session:'+state.workspace,id||'');
  list();
  render(true);
  if(!id) $('prompt').focus();
}
async function refresh(initial=false) {
  const latest=await api('state');
  const previous=state?.job;
  state=latest;
  showQueue();
  $('project').textContent=state.project;
  $('project').title=state.workspace;
  $('online').className='connected';
  $('connection').textContent='本地服务';
  $('model').textContent=state.model.split('/').pop()||'浏览模式';
  $('model').title=state.model;
  if(initial) {
    const saved=localStorage.getItem('session:'+state.workspace);
    const first=state.sessions.find(s=>!s.archived&&!s.parent_id);
    const id=state.job.running?state.job.id:state.sessions.find(s=>s.id===saved&&!s.archived)?.id||first?.id;
    await select(id||null);
  } else if(follow&&state.job.id&&state.sessions.some(s=>s.id===state.job.id)) {
    await select(state.job.id);
  } else {
    list();
    const root=current()?.root_id;
    if(sid&&!replaying&&(root===state.job.id||root===previous?.id)&&(state.job.running||previous?.running||follow)) {
      const ticket=version;
      const result=await api('session?id='+encodeURIComponent(sid));
      if(ticket===version&&!replaying) {
        const changed=result.steps.at(-1)?.id!==session?.steps.at(-1)?.id||
          JSON.stringify(result.agents)!==JSON.stringify(session?.agents);
        session=result;
        if(changed||!state.job.running) render();
      }
    }
    toolbar();
  }
  if(!state.job.running) {
    follow=false;
    if(state.job.error&&previous?.error!==state.job.error) toast(state.job.error);
  }
}
async function poll(initial=false) {
  clearTimeout(runningTimer);
  try {
    await refresh(initial);
    if(state.job.running||follow||$('queue').open) runningTimer=setTimeout(poll,state.job.running?650:2500);
  } catch(err) {
    $('online').className='';
    $('connection').textContent='连接中断';
    toast(err.message);
    runningTimer=setTimeout(()=>poll(!state),3000);
  }
}
$('new').onclick=run(async()=>{archived=false;$('query').value='';await select(null);});
$('analysisTools').onclick=run(async e=>{
  const button=e.target.closest('[data-command]');
  if(!button||button.disabled) return;
  if($('prompt').disabled) {archived=false;$('query').value='';await select(null);}
  const input=$('prompt');
  input.value='/'+button.dataset.command+' '+input.value.replace(/^\/(impact|review|test|plan)(\s+|$)/i,'');
  toolbar();
  input.focus();
});
document.addEventListener('click',run(async e=>{
  if(!e.target.closest('#more')) $('menu').hidden=true;
  const button=e.target.closest('[data-session]');
  if(button?.dataset.session) await select(button.dataset.session);
  const fill=e.target.closest('[data-fill]');
  if(fill) {$('prompt').value=fill.dataset.fill;toolbar();$('prompt').focus();}
  const test=e.target.closest('[data-run-tests]');
  if(test&&state.execute) {
    const a=session.steps.find(s=>s.id===Number(test.dataset.runTests)).analysis;
    await submitPlugin('/test run '+a.runner+' '+a.targets.join('\n'));
  }
}));
$('timeline').onchange=run(async e=>{
  if(e.target.dataset.step) await submitPlugin('/plan '+e.target.value+' '+e.target.dataset.step);
});
async function submitPlugin(text) {
  if(replaying||saving||state.job.running||$('prompt').disabled) return;
  saving=true;
  toolbar();
  try {
    await api('run',{id:sid,text});
    follow=true;
    await poll();
  } catch(err) {render();throw err;}
  finally {saving=false;toolbar();}
}
$('more').onclick=()=>$('menu').hidden=!$('menu').hidden;
function edit(fork) {
  const s=current();
  $('dialogTitle').textContent=fork?'从会话分叉':'重命名会话';
  $('turnLabel').hidden=$('warning').hidden=!fork;
  $('label').value=(fork?'分支 · ':'')+s.title.slice(0,fork?84:90);
  const points=replaying?session.steps.slice(0,cursor):session.steps;
  $('turn').innerHTML=(replaying?'':'<option value="">最新状态</option>')+points.filter(t=>t.kind==='assistant').map((s,i)=>
    '<option value="'+s.id+'">第 '+(i+1)+' 轮 · '+esc(s.text.slice(0,30))+'</option>').join('');
  if(fork&&replaying) {
    const last=points.findLast(t=>t.kind==='assistant');
    if(last) $('turn').value=last.id;
  }
  $('dialog').showModal();
  $('label').select();
}
$('rename').onclick=()=>edit(false);
$('fork').onclick=()=>edit(true);
$('dismiss').onclick=()=>$('dialog').close();
$('edit').onsubmit=run(async e=>{
  e.preventDefault();
  const fork=!$('turnLabel').hidden;
  const res=await api(fork?'fork':'meta',{id:sid,title:$('label').value,turn:Number($('turn').value)||null});
  $('dialog').close();
  if(fork) {archived=false;$('query').value='';}
  await refresh();
  await select(res.id);
});
$('archive').onclick=run(async()=>{
  await api('meta',{id:sid,archived:!current().archived});
  await refresh();
  await select(state.sessions.find(s=>s.archived===archived&&!s.parent_id)?.id||null);
});
$('prompt').oninput=()=>state&&toolbar();
$('prompt').onkeydown=e=>{
  if(e.key==='Enter'&&!e.shiftKey&&!e.isComposing) {
    e.preventDefault();
    if(!$('send').disabled&&!state.job.running) $('composer').requestSubmit();
  }
};
document.onkeydown=e=>{
  if(document.querySelector('dialog[open]')) return;
  if(e.key==='Escape'){drawer('');$('menu').hidden=true;}
  if((e.ctrlKey||e.metaKey)&&e.key.toLowerCase()==='k'){e.preventDefault();$('new').click();}
};
$('composer').onsubmit=run(async e=>{
  e.preventDefault();
  if(saving||$('send').disabled) return;
  const input=$('prompt').value.trim();
  const local=/^\/(context|compact|memory|pin|remember)(?:\s+([\s\S]*))?$/i.exec(input);
  if(!state.job.running&&local) {
    await openManager(local[1].toLowerCase(),local[2]||'');
    $('prompt').value='';
    toolbar();
    return;
  }
  saving=true;
  toolbar();
  try {
    if(state.job.running) {
      await api('stop',{id:state.job.id});
    } else {
      const text=$('prompt').value.trim();
      await api('run',{id:sid,text});
      $('prompt').value='';
      follow=true;
      archived=false;
      $('query').value='';
    }
    await poll();
  } finally {saving=false;toolbar();}
});
function showQueue() {
  const {queue,paused,job}=state;
  $('queueOpen').hidden=!queue;
  if(!queue) return;
  const count=queue.length+Number(job.running);
  $('queueCount').hidden=!count;
  $('queueCount').textContent=count;
  $('queueOpen').classList.toggle('waiting',paused&&!!queue.length);
  if(!$('queue').open) return;
  $('investigationLabel').hidden=!state.delegate;
  $('queueState').textContent=(paused?'队列已暂停':'串行执行')+' · '+queue.length+' 项等待';
  $('queueToggle').innerHTML=paused?icon('play')+'恢复执行':icon('pause')+'暂停排队任务';
  $('queueHint').textContent=paused?'恢复后按当前顺序执行。已启动的任务不受影响。':
    '停止、异常或重启后，剩余任务需手动恢复。';
  let html='';
  if(job.task) {
    html='<div class="queueItem activeJob"><div><small>'+(job.running?'当前任务':'上一项')+'</small>'+
      badge(job.status||'running')+'<b>'+esc(job.task)+'</b></div>'+
      (job.id?'<button data-session="'+esc(job.id)+'">查看</button>':'')+
      (job.running?'<button data-action="stop" data-id="'+esc(job.id)+'" '+(job.stopping||!job.id?'disabled':'')+'>'+
        (job.stopping?'停止中':'停止')+'</button>':'')+'</div>';
  }
  html+=queue.map((item,i)=>{
    const control=(action,title,glyph,disabled=false)=>'<button data-action="'+action+'" data-key="'+item.id+
      '" title="'+title+'" aria-label="'+title+'" '+(disabled?'disabled':'')+'>'+icon(glyph)+'</button>';
    return '<div class="queueItem"><small>'+String(i+1).padStart(2,'0')+'</small><div><b>'+esc(item.task)+'</b>'+
      (item.investigation?'<small>'+icon('branch')+' '+esc(item.investigation)+'</small>':'')+'</div>'+
      control('up','上移','up',!i)+control('down','下移','down',i===queue.length-1)+control('cancel','取消排队','close')+'</div>';
  }).join('');
  if(job.error) html+='<p class="bad">'+esc(job.error)+'</p>';
  html||='<p>暂无任务。可以先暂停队列，安排好顺序后再执行。</p>';
  if(queueHTML!==html) {
    $('queueList').innerHTML=html;
    queueHTML=html;
  }
}
let queueHTML;
$('queueOpen').onclick=run(async()=>{
  $('queueError').textContent='';
  $('queue').showModal();
  await poll();
});
$('queueClose').onclick=()=>$('queue').close();
async function queueAction(action,params={}) {
  $('queueError').textContent='';
  $('queue').inert=true;
  try {
    if(action==='stop') await api('stop',params);
    else await api('queue',{action,...params});
    if(action==='add') $('queueForm').reset();
    await poll();
  } finally {$('queue').inert=false;}
}
$('queueForm').onsubmit=run(async e=>{
  e.preventDefault();
  await queueAction('add',{text:$('queueTask').value,investigation:state.delegate?$('investigation').value:''});
  $('queueTask').focus();
});
$('queueToggle').onclick=run(()=>queueAction(state.paused?'resume':'pause'));
$('queueList').onclick=run(async e=>{
  const button=e.target.closest('button');
  if(!button) return;
  const {action,key,id,session}=button.dataset;
  if(session) {$('queue').close();return;}
  await queueAction(action,action==='stop'?{id}:{key:Number(key)});
});
const tiers={pin:'会话置顶',short:'短期记忆',long:'长期记忆',index:'仅标题索引'};
const categories={project:'项目',user:'偏好',feedback:'反馈',reference:'参考'};
let memories={};
function showContext(info) {
  const {current:c,last:l,limit}=info;
  const roles={system:'系统规则',user:'用户消息',assistant:'助手消息',tool:'工具结果',skill:'技能',summary:'摘要',memory:'记忆'};
  const rows=Object.entries(c.roles).map(([role,data])=>'<div class="metric">'+esc(roles[role]||role)+
    ' · '+fmt(data.count)+' 条<b>'+fmt(data.chars)+' 字符</b></div>').join('');
  const refs=Object.entries(l?.sources||{}).map(([key,ids])=>'<p>'+esc(tiers[key]||key)+'　'+esc(ids.join(' · '))+'</p>').join('');
  $('contextStats').innerHTML='<h3>'+icon('layers')+(sid?'当前会话':'新会话预览')+'<small>'+fmt(c.count)+' 条消息</small></h3>'+
    '<div class="total">'+fmt(c.chars)+' <small>/ '+fmt(limit)+' 字符压缩阈值</small></div>'+
    '<progress aria-label="上下文字符数" max="'+limit+'" value="'+c.chars+'"></progress>'+rows+
    '<p>项目规则 '+(c.rules?'已载入 AGENTS.md':'未载入')+'</p><p>已加载技能　'+esc(c.skills.join(' · ')||'无')+'</p>'+
    '<p>可用技能　'+esc(info.skills.join(' · ')||'无')+'</p>'+
    '<div class="lastRequest"><h3>'+icon('activity')+'上次模型请求</h3>'+(l?
    '<p>'+esc(l.model)+' · '+fmt(l.count)+' 条消息 · '+fmt(l.tools)+' 个工具'+(l.tokens!=null?' · 预计输入 '+fmt(l.tokens)+' Token':'')+'</p>'+
    (refs||'<p>'+(l.sources?'未附带记忆':'旧记录未标注记忆来源')+'</p>'):'<p>当前会话尚无模型请求</p>')+'</div>';
  $('compactNow').disabled=!sid||(c.roles.assistant?.count||0)<=2;
  $('compactNote').disabled=$('compactNow').disabled;
  if($('compactNow').disabled) $('manageStatus').textContent='超过两轮回答后可压缩。';
}
function showMemories() {
  const term=$('memoryQuery').value.trim().toLowerCase();
  $('memoryList').innerHTML=['pin','short','long'].map(scope=>{
    const rows=memories[scope].filter(m=>[m.title,m.content,m.id,m.tags,categories[m.category]].join(' ').toLowerCase().includes(term));
    const blank=scope==='pin'&&!sid?'请先建立会话，再添加置顶。':term?'没有匹配的记忆':'暂无记录';
    return '<div class="tier"><h3>'+tiers[scope]+'<span>'+rows.length+'</span></h3>'+(
      rows.map(m=>'<div class="memoryItem"><div><small>'+esc(m.id)+' · '+esc(scope==='short'?m.expires_at.slice(0,10)+' 到期':
        scope==='pin'?'仅当前会话':categories[m.category])+'</small>'+(m.title?'<b>'+esc(m.title)+'</b>':'')+
        '<p>'+esc(m.content)+'</p></div><button data-remove="'+esc(m.id)+'" data-scope="'+scope+'">移除</button></div>').join('')||
      '<p>'+blank+'</p>')+'</div>';
  }).join('');
}
function changeScope() {
  const scope=$('scope').value;
  $('memoryTitleField').hidden=$('categoryField').hidden=$('memoryTitle').disabled=scope!=='long';
  $('ttlField').hidden=$('ttl').disabled=scope!=='short';
}
function addMemory(scope='long',text='') {
  if(scope==='pin'&&!sid) throw Error('请先建立会话。');
  $('memoryForm').reset();
  $('memoryForm').hidden=false;
  $('scope').value=scope;
  $('memoryText').value=text;
  changeScope();
  $(scope==='long'?'memoryTitle':'memoryText').focus();
}
async function openManager(command,arg='') {
  const ctx=command==='context'||command==='compact', id=sid;
  const button=ctx?$('contextOpen'):$('memoryOpen');
  if(button.disabled||button.hidden) throw Error('请检查插件开关并切换到当前项目的活动会话。');
  const data=ctx?await api('context',{id}):state.memory?await api('memory',{id}):null;
  if(sid!==id) return;
  $('manageTitle').textContent=ctx?'上下文管理':'项目记忆';
  $('manageStatus').textContent='';
  $('contextPanel').hidden=!ctx;
  $('memoryPanel').hidden=ctx;
  $('manage').showModal();
  if(ctx) {
    showContext(data);
    $('compactNote').value=arg;
  } else {
    $('memoryTools').hidden=!data;
    if(!data) {$('manageStatus').textContent='项目记忆未启用，请用 --enable-memory 启动工作台。';return;}
    memories=data;
    $('memoryForm').hidden=true;
    $('scope').querySelector('option[value="pin"]').disabled=!sid;
    $('memoryQuery').value=command==='memory'?arg:'';
    showMemories();
    if(command==='pin'||command==='remember') addMemory(command==='pin'?'pin':'long',arg);
  }
}
$('contextOpen').onclick=run(()=>openManager('context'));
$('memoryOpen').onclick=run(()=>openManager('memory'));
$('manageClose').onclick=()=>$('manage').close();
$('manage').onclose=()=>{memories={};$('memoryList').replaceChildren();$('memoryForm').reset();};
$('compactForm').onsubmit=run(async e=>{
  e.preventDefault();
  $('compactNow').disabled=true;
  try {
    const result=await api('compact',{id:sid,note:$('compactNote').value});
    if(result.compacted) {
      session=await api('session?id='+encodeURIComponent(sid));
      render();
      showContext(await api('context',{id:sid}));
      $('manageStatus').textContent='压缩完成，'+fmt(result.before_chars)+' → '+fmt(result.after_chars)+' 字符。';
    } else $('manageStatus').textContent='当前无需压缩。';
  } catch(err) {$('compactNow').disabled=false;throw err;}
});
$('memoryQuery').oninput=showMemories;
$('scope').onchange=changeScope;
$('addMemory').onclick=()=>addMemory();
$('cancelMemory').onclick=()=>$('memoryForm').hidden=true;
$('memoryForm').onsubmit=run(async e=>{
  e.preventDefault();
  $('saveMemory').disabled=true;
  try {
    memories=await api('memory',{id:sid,action:'save',scope:$('scope').value,content:$('memoryText').value,
      category:$('category').value,title:$('memoryTitle').value,ttl:$('ttl').value});
    $('memoryForm').hidden=true;
    $('memoryQuery').value='';
    showMemories();
    $('manageStatus').textContent='记忆已保存。';
  } finally {$('saveMemory').disabled=false;}
});
$('memoryList').onclick=run(async e=>{
  const btn=e.target.closest('[data-remove]');
  if(!btn||!confirm('确认移除记忆 '+btn.dataset.remove+'？历史对话和已发送的请求不会改变。')) return;
  memories=await api('memory',{id:sid,action:'remove',scope:btn.dataset.scope,item:btn.dataset.remove});
  showMemories();
  $('manageStatus').textContent='记忆已移除。';
});
let catalog, mcpTab=false;
function pluginSwitch(item,index,server) {
  return '<button class="switch" role="switch" aria-label="'+esc(item.title||item.name)+'" aria-checked="'+item.enabled+
    '" data-index="'+index+'"'+(server!=null?' data-server="'+server+'"':'')+
    (item.locked||server!=null&&!catalog.execute?' disabled':'')+'></button>';
}
function showPlugins() {
  $('localPlugins').classList.toggle('active',!mcpTab);
  $('mcpPlugins').classList.toggle('active',mcpTab);
  const iconsByKey={review:'shield',impact:'branch',test:'test',plan:'plan',memory:'book',context:'layers'};
  if(!mcpTab) {
    $('pluginsBody').innerHTML='<p>设置保存在本项目的会话库中，下次任务生效。</p>'+catalog.plugins.map((item,i)=>
      '<div class="pluginRow"><span class="square">'+icon(iconsByKey[item.key]||'code')+'</span><div><b>'+esc(item.title)+
      '</b><p>'+esc(item.locked?'启动时使用 --enable-memory 开启':item.description)+'</p></div>'+pluginSwitch(item,i)+'</div>').join('');
    return;
  }
  const notice=catalog.execute?'发现和调用会启动本机程序。只授权可信工具，模型可在主会话中直接调用。':
    '本机 MCP 需要 --allow-exec、默认工具集和本地执行环境。';
  $('pluginsBody').innerHTML='<p>'+notice+'</p>'+(catalog.servers.map((server,i)=>
    '<div class="serverHead">'+icon('terminal')+'<b>'+esc(server.name)+'</b><small>stdio</small>'+
    '<button data-discover="'+i+'" '+(catalog.execute?'':'disabled')+'>'+(server.discovered?'重新发现':'连接并发现')+'</button></div>'+
    (server.tools.map((tool,j)=>'<div class="pluginRow"><div><b>'+esc(tool.name)+'</b><p>'+esc(tool.description)+'</p>'+
      '<details><summary>参数说明'+icon('arrow')+'</summary><pre>'+esc(JSON.stringify(tool.schema,null,2))+'</pre></details>'+
      (tool.locked?'<small>启动时已禁用</small>':tool.enabled&&catalog.execute?
        '<button class="link" data-try="'+j+'" data-server="'+i+'">填入调用示例'+icon('arrow')+'</button>':'')+
      '</div>'+pluginSwitch(tool,j,i)+'</div>').join('')||
      '<p>'+(server.discovered?'未发现工具。':'尚未连接，发现后可逐项授权。')+'</p>')).join('')||
    '<div class="lastRequest">未配置 MCP 服务。启动时添加 <code>--mcp-config examples/mcp_demo.json</code> 可体验离线示例。</div>');
}
$('pluginsOpen').onclick=run(async()=>{
  catalog=await api('plugins',{});
  $('pluginsStatus').textContent='';
  showPlugins();
  $('plugins').showModal();
});
$('pluginsClose').onclick=()=>$('plugins').close();
$('localPlugins').onclick=()=>{mcpTab=false;showPlugins();$('pluginsStatus').textContent='';};
$('mcpPlugins').onclick=()=>{mcpTab=true;showPlugins();$('pluginsStatus').textContent='';};
$('pluginsBody').onclick=run(async e=>{
  const btn=e.target.closest('button');
  if(!btn||btn.disabled) return;
  const d=btn.dataset;
  const server=catalog.servers[d.server??d.discover];
  if(d.try!=null) {
    const tool=server.tools[d.try], values={};
    for(const [name,prop] of Object.entries(tool.schema.properties)) {
      if(prop.default!==undefined||tool.schema.required?.includes(name))
        values[name]=prop.default??({integer:0,number:0,boolean:false,array:[],object:{}}[prop.type]??'');
    }
    if($('prompt').disabled) await select(null);
    if($('prompt').value.trim()&&!confirm('用工具调用示例替换当前草稿？')) return;
    $('prompt').value='/mcp '+tool.alias+' '+JSON.stringify(values);
    $('plugins').close();toolbar();$('prompt').focus();return;
  }
  const item=server?server.tools[d.index]:catalog.plugins[d.index];
  const body=d.discover!=null?{action:'discover',key:server.name}:server?
    {action:'grant',key:server.name,tool:item.name,enabled:!item.enabled}:
    {action:'switch',key:item.key,enabled:!item.enabled};
  if(body.action==='grant'&&body.enabled&&!confirm('允许主会话直接调用 '+server.name+' / '+item.name+'？该服务以本机用户权限运行。')) return;
  $('pluginsBody').inert=true;
  $('pluginsStatus').textContent=body.action==='discover'?'正在连接本地服务…':'正在保存…';
  try {
    catalog=await api('plugins',body);
    showPlugins();
    await refresh();
    $('pluginsStatus').textContent=body.action==='discover'?'发现完成，连接已关闭。调用时会重新连接。':'设置已保存。';
  } finally {$('pluginsBody').inert=false;}
});
pause();
poll(true);
