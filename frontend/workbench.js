import {draw} from './data-visual.js';

const $ = id => document.getElementById(id);
const statusNames = {scheduled: '已安排', queued: '候补', held: '留置'};
const reasons = {
  assigned:'通过规则校验', custody_locked:'原单处于保护期', missing_clearance:'签认依据未齐', missed_window:'作业时窗已过',
  requires_evidence:'读数待补查', budget_exhausted:'额度已满', area_limit:'片区额度已满', cohort_limit:'分类额度已满',
  unknown_or_sparse_cohort:'分类样本不足', insufficient_readings:'关键读数缺失', outlying_signals:'多项读数超出历史范围',
  local_baseline_better:'该类使用历史基线', baseline_better:'使用历史基线', holdout_too_small:'回验样本不足',
};
const scopeNames = {settled:'已结算', accrued:'挂账待同类回验', pending_actual:'待实绩', out_of_scope:'不在结算范围', already_settled:'前单已结'};
const settlementReasons = {
  within_allowance:'实占未超允许', overtime:'超时计责', cohort_backcheck_missing:'缺同类回验先挂账',
  cohort_backcheck_arrived:'同类回验到达后结算', actual_not_received:'未收离泊实绩', signed_not_scheduled:'已签但未排班',
  settled_by_earlier_statement:'结算单已固定', unloading_actual_missing:'缺卸载实绩，停航计责待核',
  basis_not_frozen:'原签发未冻结依据', duplicate_actual:'离泊实绩重复冲突', late_actual:'晚到实绩走补结',
};
const getReason = value => reasons[value] || (value?.startsWith('channel_exhausted') ? '专用渠道用满' : '按单据保护规则留置');
const getSettlementReason = value => settlementReasons[value] || value;
const format = n => typeof n === 'number' ? new Intl.NumberFormat('zh-CN', {maximumFractionDigits: 2}).format(n) : '—';
let preview, picked, requestCount = 0, detailCount = 0, settlementPreview, settlementRegistryVersion = 0;

function node(tag, text, cls){
  const element = document.createElement(tag);
  if(text != null) element.textContent = text;
  if(cls) element.className = cls;
  return element;
}

async function api(path, options){
  const result = await fetch(path, options);
  const data = await result.json();
  if(!result.ok){
    const messages = {register_changed:'登记台账已有新版本，请重算后复核。', plan_changed:'计划内容已更新，请重算。', nothing_to_publish:'当前计划没有可签发的单据。', invalid_operator:'请填写有效签发人。'};
    throw new Error(messages[data.detail] || (typeof data.detail === 'string' ? data.detail : '服务暂时无法处理此请求。'));
  }
  return data;
}

function filtered(){
  if(!preview) return [];
  return preview.plan.rows.filter(row => $('filter').value === 'all' || $('filter').value === row.status);
}

function renderList(){
  const rows = filtered();
  $('list').replaceChildren();
  if(!rows.length) $('list').append(node('li', '当前筛选下没有单据。', 'empty'));
  for(const row of rows){
    const line = node('li');
    const button = node('button', null, 'ticket');
    button.type = 'button';
    button.dataset.key = row.key;
    button.setAttribute('aria-pressed', String(row.key===picked));
    const identity = node('span', null, 'object');
    identity.append(node('strong', row.key), node('small', row.cohort));
    button.append(identity, node('span', format(row.forecast), 'reading'), node('span', statusNames[row.status], `badge ${row.status}`));
    button.addEventListener('click', () => select(row.key));
    line.append(button);
    $('list').append(line);
  }
  $('shown').textContent = `${rows.length} 张`;
  draw($('plot'), rows, preview, select);
}

function pair(parent, label, value){
  parent.append(node('dt', label), node('dd', value));
}

async function select(key){
  const ticket = preview.plan.rows.find(row => row.key===key);
  if(!ticket) return;
  const serial = ++detailCount;
  picked = key;
  $('detail-key').textContent = key;
  $('detail').setAttribute('aria-busy', 'true');
  for(const button of $('list').querySelectorAll('button')) button.setAttribute('aria-pressed', String(button.dataset.key===key));
  try {
    const data = await api(`/api/tickets/${encodeURIComponent(key)}`);
    if(serial!==detailCount) return;
    const details = node('dl');
    pair(details, '片区 / 分类', `${data.area} · ${data.cohort}`);
    pair(details, statusNames[ticket.status], getReason(ticket.reason));
    pair(details, '作业约束', ticket.rule);
    pair(details, '需求量', `${ticket.demand} · ${ticket.costs.join(' / ')}`);
    pair(details, preview.target, `${format(ticket.forecast)} (${format(ticket.lower)}–${format(ticket.upper)})`);
    pair(details, '距截止', `${format(ticket.remaining_hours)} 小时`);
    pair(details, '单据修订', `R${data.evidence.revision}`);
    if(data.review.fallback) pair(details, '预测依据', getReason(data.review.fallback));
    for(const [label,value] of Object.entries(data.measurements)) pair(details, label, format(value));
    for(const item of data.indicators) pair(details, item.label, `${format(item.value)}${item.uses_imputation ? ' · 含补值' : ''}`);
    const proof = ticket.operational_evidence;
    if(Object.keys(proof.quantities).length) pair(details, proof.name, Object.values(proof.quantities).map(format).join(' / '));
    const biggest = data.estimator.effects[0];
    if(biggest) pair(details, '主要读数影响', `${biggest.signal} ${format(biggest.delta)}`);
    $('detail').replaceChildren(details);
  } catch(error){
    if(serial===detailCount) $('detail').replaceChildren(node('p', error.message));
  } finally {
    if(serial===detailCount) $('detail').setAttribute('aria-busy', 'false');
  }
}

async function refreshSettlement(){
  const release = Number($('settlement-release').value || 0);
  if(!release){
    $('settlement-note').textContent = '请填写已签版本号。';
    return;
  }
  try {
    const [statement, registry] = await Promise.all([api(`/api/releases/${release}/settlement`), api('/api/settlements')]);
    settlementPreview = statement;
    settlementRegistryVersion = registry.version;
    renderSettlement();
  } catch(error){
    settlementPreview = null;
    $('settlement-body').replaceChildren();
    $('settlement-publish').disabled = true;
    $('settlement-csv').hidden = true;
    $('settlement-note').textContent = error.message;
  }
}

function renderSettlement(){
  const statement = settlementPreview;
  if(!statement) return;
  const totals = statement.reconciliation;
  const details = node('dl');
  pair(details, '签发版本 / 截止', `V${statement.release_version} · ${statement.cutoff.slice(0,16).replace('T',' ')} · ${statement.kind === 'supplementary' ? '补结' : '结算'}`);
  pair(details, '已结算 / 可结算', `${totals.settled_count} 单${statement.replay ? ' · 已登记' : ''}`);
  pair(details, '实占 / 扣时', `${format(totals.occupied_hours)} / ${format(totals.deducted_hours)} 小时`);
  pair(details, '计责 / 允许', `${format(totals.chargeable_hours)} / ${format(totals.allowed_hours)} 小时`);
  pair(details, '超时', `${format(totals.overtime_hours)} 小时`);
  pair(details, '停航重叠卸载', `${format(totals.stoppage_overlap_chargeable_hours)} 计责 · ${format(totals.stoppage_overlap_deducted_hours)} 扣时`);
  const counts = Object.entries(totals.counts || {}).filter(([,value]) => value).map(([name,value]) => `${scopeNames[name] || name} ${value}`);
  if(counts.length) pair(details, '去向', counts.join(' · '));
  const settled = statement.lines.filter(line => line.scope === 'settled').slice(0, 6);
  for(const line of settled) pair(details, `${line.key} 超时`, `${format(line.overtime_hours)} 小时 · 实占 ${format(line.occupied_hours)} / 扣 ${format(line.deducted_hours)}`);
  const waiting = statement.lines.filter(line => ['pending_actual','accrued','already_settled'].includes(line.scope)).slice(0, 4);
  for(const line of waiting) pair(details, line.key, `${scopeNames[line.scope]} · ${getSettlementReason(line.reason)}`);
  $('settlement-body').replaceChildren(details);
  $('settlement-scope').textContent = `${statement.document.slice(0,12)}`;
  $('settlement-csv').href = `/api/releases/${statement.release_version}/settlement.csv`;
  $('settlement-csv').hidden = false;
  $('settlement-publish').disabled = Boolean(statement.replay) || statement.settleable === false;
  const unaccounted = statement.lines.filter(line => ['pending_actual','accrued'].includes(line.scope)).length;
  $('settlement-note').textContent = unaccounted ? `${unaccounted} 单待实绩或待同类回验，可登记其余结算；晚到记录另行补结。` : '全部已排班单据均已结算。';
}

function stats(){
  const {audit} = preview.plan;
  $('scheduled').textContent = audit.counts.scheduled;
  $('queued').textContent = audit.counts.queued;
  $('held').textContent = audit.counts.held;
  $('spent').textContent = `${audit.spent} / ${audit.capacity}`;
  $('version').textContent = `登记 V${preview.version} · 回验 ${preview.backcheck.overall.count} 单`;
  $('csv').href = `/api/plan.csv?budget=${preview.plan.budget}`;
  $('publish').disabled = audit.counts.scheduled===0;
  const review = node('dl');
  pair(review,'误差指标',preview.backcheck.metric);
  pair(review,'模型 / 历史基线',`${format(preview.backcheck.overall.model_loss)} / ${format(preview.backcheck.overall.baseline_loss)}`);
  pair(review,'历史高风险覆盖',`${preview.replay.model.exposed-preview.replay.model.missed} / ${preview.replay.model.exposed}`);
  preview.channels.forEach((channel,index) => pair(review,channel,`${audit.channels_used[index]} 已用 · ${audit.reserved[index]} 留储 · ${audit.channels_remaining[index]} 余量`));
  $('evidence').replaceChildren(review);
}

async function refresh(budget){
  const sequence = ++requestCount;
  ++detailCount;
  $('recalc').disabled = true;
  $('publish').disabled = true;
  $('message').textContent = '正在计算…';
  try {
    const result = await api(`/api/plan?budget=${budget}`);
    if(sequence!==requestCount) return;
    preview = result;
    $('message').textContent = `已按 ${preview.plan.budget} 额度计算`;
    stats();
    renderList();
    const key = filtered().find(row => row.key===picked)?.key || filtered()[0]?.key || preview.plan.rows[0]?.key;
    if(key) await select(key);
  } catch(error){
    if(sequence===requestCount) $('message').textContent = error.message;
  } finally {
    if(sequence===requestCount) $('recalc').disabled = false;
  }
}

$('plan-form').addEventListener('submit', event => {
  event.preventDefault();
  refresh($('budget').value);
});
$('intake-form').addEventListener('submit', async event => {
  event.preventDefault();
  const content = $('intake-text').value;
  if(!content.trim()){
    $('intake-result').textContent = '请粘贴实绩 CSV。';
    return;
  }
  $('intake-submit').disabled = true;
  try {
    const reply = await api('/api/settlement-inputs',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({kind: $('intake-kind').value, content})});
    const conflicts = reply.conflicts.length ? ` · 冲突 ${reply.conflicts.length}` : '';
    $('intake-result').textContent = `已录入 ${reply.accepted} 条 · 隔离 ${reply.rejected.length}${conflicts}`;
    $('intake-text').value = '';
    await refreshSettlement();
  } catch(error){
    $('intake-result').textContent = error.message;
  } finally {
    $('intake-submit').disabled = false;
  }
});
$('settlement-release').addEventListener('change', refreshSettlement);
$('settlement-form').addEventListener('submit', async event => {
  event.preventDefault();
  if(!settlementPreview || settlementPreview.replay) return;
  const requested = settlementPreview;
  $('settlement-publish').disabled = true;
  $('settlement-note').textContent = '正在登记结算…';
  try {
    const args = {release_version: requested.release_version, cutoff: requested.cutoff, document: requested.document,
                  expected_version: Number(settlementRegistryVersion || 0), operator: $('settlement-operator').value.trim()};
    const reply = await api('/api/settlements',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(args)});
    settlementRegistryVersion = reply.version;
    $('settlement-issued').textContent = `${reply.replay ? '已有结算单' : '结算登记'} V${reply.version} · ${reply.kind === 'supplementary' ? '补结' : '结算'} ${reply.item_count} 单`;
    await refreshSettlement();
  } catch(error){
    $('settlement-note').textContent = error.message;
  } finally {
    $('settlement-publish').disabled = false;
  }
});
$('filter').addEventListener('change', () => {
  renderList();
  const rows = filtered();
  if(rows.length && !rows.some(row => row.key===picked)) select(rows[0].key);
});
$('signature').addEventListener('submit', async event => {
  event.preventDefault();
  if(!preview) return;
  const requested = preview;
  $('publish').disabled = true;
  $('recalc').disabled = true;
  $('message').textContent = '正在登记…';
  try {
    const args = {budget: requested.plan.budget, expected_version: requested.version, document: requested.document, operator: $('operator').value.trim()};
    const reply = await api('/api/releases',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(args)});
    const saved = await api(`/api/releases/${reply.version}`);
    const state = await api('/healthz');
    if(saved.release.document!==requested.document) throw new Error('保存结果和预览校验码不一致。');
    preview.version = state.version;
    $('issued').textContent = `${reply.replay ? '已登记版本' : '签发成功'} V${reply.version} · ${reply.item_count} 张`;
    $('message').textContent = '签发记录已核对';
    $('settlement-release').value = reply.version;
    await refreshSettlement();
    stats();
  } catch(error){
    $('message').textContent = error.message;
  } finally {
    $('recalc').disabled = false;
    $('publish').disabled = preview.plan.audit.counts.scheduled===0;
  }
});
refresh($('budget').value);
