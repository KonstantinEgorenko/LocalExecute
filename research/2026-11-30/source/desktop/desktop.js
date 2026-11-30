'use strict';

const invoke = window.__TAURI__.core.invoke;
const core = async (operation, options = {}) => {
    const result = await invoke('application', {request: {operation, ...options}});
    if (result?.status === 'ERROR') throw new Error(result.code + ' — ' + result.message);
    return result;
};
const {byId: get, all} = window.controlRoom;
let language = localStorage.getItem('localexecute.language') === 'en' ? 'en' : 'ru';
const tr = (ru, en) => language === 'en' ? en : ru;
const make = (tag, value, css) => {
    const node = document.createElement(tag);
    if (value !== undefined) node.textContent = value;
    if (css) node.className = css;
    return node;
};
const button = (label, action, css = 'btn-quiet') => {
    const control = make('button', label, css);
    control.onclick = async () => {
        control.disabled = true;
        try { await action(); }
        catch (error) { notify(String(error)); }
        finally { control.disabled = false; }
    };
    return control;
};
const json = value => make('pre', JSON.stringify(value, null, 2), 'desktop-data');
const screens = {
    new: ['Новая миссия', 'New mission'], projects: ['Проекты', 'Projects'],
    active: ['Активная миссия', 'Active mission'], history: ['История', 'History'],
    results: ['Результаты', 'Results'], models: ['Модели', 'Models'],
    resources: ['Ресурсы', 'Resources'], settings: ['Настройки', 'Settings']
};
let page = 'new', generation = 0, runs = [], eventRun = null, eventRows = [];
let selected = localStorage.getItem('swarm.run');
let draft = {repository: '', objective: '', assurance: 'independent'};
const active = row => !row.outcome && (row.process === 'RUNNING'
    || (row.process === 'NOT_REGISTERED' && !row.dispatch));
let refreshing = false;
const observedStage = {
    MISSION_PLANNING_STARTED: ['Составление плана', 'Planning started'],
    MISSION_PLANNED: ['План утверждён', 'Plan prepared'],
    CANDIDATE_LEASE_CREATED: ['Рабочий каталог готов', 'Worktree ready'],
    MODEL_CALL_STARTED: ['Модель начала работу', 'Model started'],
    MODEL_CALL_FINISHED: ['Модель ответила', 'Model responded'],
    TOOL_CALL_STARTED: ['Операция Worker', 'Worker operation'],
    VERIFICATION_FINISHED: ['Проверка кандидата', 'Candidate verification'],
    CRITIC_FINISHED: ['Ревью результата', 'Critic review'],
    JUDGE_FINISHED: ['Решение Judge', 'Judge decision'],
    REPLAN_FINISHED: ['План пересмотрен', 'Replanning finished'],
    MISSION_FAILED: ['Миссия завершилась с ошибкой', 'Mission failed'],
    MISSION_COMPLETED: ['Миссия завершена', 'Mission completed']
};
const statusNames = {
    ADMITTED: ['Допуск подтверждён', 'Admitted'],
    COMPLETED: ['Завершено', 'Completed'], FAILED: ['Ошибка', 'Failed'],
    BLOCKED: ['Заблокировано', 'Blocked'], INTERRUPTED: ['Остановлено', 'Interrupted'],
    RUNNING: ['Выполняется', 'Running'], NOT_REGISTERED: ['Подготовка', 'Preparing'],
    DEAD: ['Процесс завершён', 'Process exited'], PUBLIC_VERIFIED: ['Публичные тесты пройдены', 'Public tests passed'],
    UNSUPPORTED: ['Проект не поддерживается', 'Unsupported project'],
    ACCEPT: ['Принято', 'Accepted'], PASSED: ['Пройдено', 'Passed']
};
const statusLabel = value => statusNames[value] ? tr(...statusNames[value]) : value;
const titleFor = row => row.objective || row.mission_id || row.run_id;
const labelFor = row => statusLabel(row.outcome || row.state || row.dispatch?.status || row.process);
const modeFor = mode => mode === 'OFFLINE_TEST_DOUBLE'
    ? tr('Офлайн-тест · ответы имитированы', 'Offline test · simulated responses')
    : tr('Реальный запуск', 'Live run');
const diagnostic = (data, ru = 'Технические сведения', en = 'Technical details') => {
    const details = make('details', undefined, 'desktop-details');
    details.append(make('summary', tr(ru, en)), json(data));
    return details;
};
function factsFor(rows) {
    const facts = make('dl', undefined, 'desktop-facts');
    for (const [label, value] of rows) {
        if (value !== undefined && value !== null && value !== '') facts.append(make('dt', label), make('dd', value));
    }
    return facts;
}
const errorLabels = {
    PROJECT_NOT_ENROLLED: ['Проект требует регистрации владельцем.', 'The owner must enroll this project.'],
    PROJECT_BASE_CHANGED: ['Исходное дерево изменилось. Нужна проверка владельца.', 'The base tree changed. Owner verification is required.'],
    OBJECTIVE_NOT_ENROLLED: ['Выберите утверждённую задачу проекта.', 'Choose an approved objective for this project.'],
    PROJECT_QUALIFICATION_STALE: ['Обновите квалификацию проекта.', 'Refresh the project qualification.'],
    OFFLINE_CODING_QUALIFICATION_STALE: ['Требуется свежая офлайн-квалификация Core.', 'Core requires a fresh offline qualification.'],
    INDEPENDENT_AUTHORITY_UNAVAILABLE: ['Независимый проверяющий недоступен.', 'The independent verifier is unavailable.']
};

function notify(message) {
    const toast = get('toast');
    toast.textContent = message;
    toast.classList.add('show');
    clearTimeout(notify.timer);
    notify.timer = setTimeout(() => toast.classList.remove('show'), 5500);
}
function chooseRun(id) {
    selected = id;
    localStorage.setItem('swarm.run', id);
}
function listing() {
    const items = runs.map(row => {
        const item = button(titleFor(row),
        () => { chooseRun(row.run_id); return show(active(row) ? 'active' : 'results'); },
        'mission-entry' + (selected === row.run_id ? ' selected' : '')
        );
        item.append(make('small', labelFor(row) + ' · ' + modeFor(row.mode)));
        return item;
    });
    get('mission-list').replaceChildren(...items);
    get('mission-count').textContent = runs.length;
}
function panel(title) {
    const body = make('section', undefined, 'panel desktop-panel');
    body.append(make('h1', title));
    get('desktop-view').replaceChildren(body);
    return body;
}
function field(label, input) {
    const row = make('label', label, 'desktop-field');
    row.append(input);
    return row;
}
function output(target, data) { target.replaceChildren(json(data)); }

async function newMission(body) {
    const select = make('select');
    const repo = make('input');
    repo.placeholder = tr('Абсолютный путь к репозиторию', 'Absolute repository path');
    repo.value = draft.repository;
    const objective = make('textarea');
    objective.value = draft.objective;
    objective.maxLength = 4000;
    objective.rows = 5;
    objective.placeholder = tr('Что нужно изменить в проекте?', 'What should change in the project?');
    const assurance = make('select');
    assurance.add(new Option(tr('Независимая приёмка', 'Independent acceptance'), 'independent'));
    assurance.add(new Option(tr('Только публичные тесты', 'Public tests only'), 'public-only'));
    assurance.value = draft.assurance;
    const inspection = make('div');
    const readiness = make('div');
    const confirmed = make('input');
    confirmed.type = 'checkbox';
    let admission = null;
    let ready = false;
    let requestRunning = false;
    const synchronize = () => {
        draft = {repository: repo.value, objective: objective.value, assurance: assurance.value};
        admission = null;
        confirmed.checked = false;
        start.disabled = true;
        inspection.textContent = '';
    };
    const probe = button(tr('Проверить допуск', 'Check admission'), async () => {
        const requested = {...draft};
        const result = await core('inspect', requested);
        if (Object.keys(requested).some(key => requested[key] !== draft[key])) return;
        admission = result;
        inspection.replaceChildren(make('strong', statusLabel(result.status)));
        if (result.code) inspection.append(make('p', errorLabels[result.code] ? tr(...errorLabels[result.code]) : result.code));
        if (result.scope) inspection.append(factsFor([
            [tr('Можно изменить', 'Editable'), result.scope.editable_existing_files.join(', ')],
            [tr('Только чтение', 'Read-only'), result.scope.immutable_files.join(', ')],
            [tr('Можно создать', 'May create'), result.scope.allowed_new_file_patterns.join(', ') || '—'],
            [tr('Инструменты', 'Tools'), result.scope.tools.join(', ')]
        ]));
        inspection.append(diagnostic(result));
        start.disabled = !(result.status === 'ADMITTED' && ready && confirmed.checked);
    });
    const doctor = button(tr('Проверить среду', 'Check environment'), async () => {
        const data = await core('doctor');
        ready = data.result?.status === 'PASS';
        readiness.replaceChildren(make('strong', ready ? tr('Среда готова', 'Environment ready')
            : tr('Проверьте состояние среды', 'Review environment checks')), diagnostic(data.result ?? data));
        start.disabled = !(admission?.status === 'ADMITTED' && ready && confirmed.checked);
    });
    const start = make('button', tr('Запустить миссию', 'Start mission'), 'btn-primary');
    start.disabled = true;
    start.onclick = async () => {
        if (!confirmed.checked || !ready || admission?.status !== 'ADMITTED' || requestRunning) return;
        requestRunning = true;
        start.disabled = true;
        try {
            const key = JSON.stringify(draft);
            const pending = JSON.parse(localStorage.getItem('swarm.pending_request') || 'null');
            const id = pending?.key === key ? pending.id : crypto.randomUUID().replaceAll('-', '');
            localStorage.setItem('swarm.pending_request', JSON.stringify({key, id}));
            const result = await core('submit', {...draft, run_id: id, confirmed: true});
            chooseRun(result.run_id);
            localStorage.removeItem('swarm.pending_request');
            await show('active');
        } catch (error) {
            notify(String(error));
            start.disabled = false;
        } finally { requestRunning = false; }
    };
    confirmed.onchange = () => { start.disabled = !(admission?.status === 'ADMITTED' && ready && confirmed.checked); };
    for (const control of [repo, objective, assurance]) control.oninput = synchronize;
    const folder = button(tr('Выбрать папку', 'Choose folder'), async () => {
        const value = await invoke('choose_repository');
        if (value) { repo.value = value; synchronize(); }
    });
    const composer = make('section', undefined, 'desktop-composer');
    composer.append(field(tr('Задача', 'Task'), objective),
        field(tr('Подтверждаю запуск локальных моделей и Docker', 'I confirm local model and Docker execution'), confirmed), start);
    const setup = make('section', undefined, 'desktop-setup');
    setup.append(field(tr('Проект', 'Project'), select), field(tr('Репозиторий', 'Repository'), repo), folder,
        field(tr('Уровень проверки', 'Verification level'), assurance), probe, inspection, doctor, readiness);
    const split = make('div', undefined, 'desktop-split');
    split.append(composer, setup);
    body.append(split);
    const projects = await core('projects');
    select.add(new Option(tr('Выбрать запись из реестра', 'Choose an enrolled project'), ''));
    for (const project of projects) select.add(new Option(project.project_id, project.repository));
    select.onchange = () => {
        const project = projects.find(record => record.repository === select.value);
        if (!project) return;
        repo.value = project.repository;
        objective.value = project.approved_objectives[0];
        assurance.value = project.assurance_modes.includes('independent') ? 'independent' : 'public-only';
        synchronize();
    };
}

async function refreshActive() {
    if (refreshing) return;
    refreshing = true;
    try {
        runs = await core('list');
        listing();
        if (page !== 'active') return;
        if (!selected) {
            const first = runs.find(active) || runs[0];
            if (first) chooseRun(first.run_id);
        }
        if (!selected) return;
        const id = selected;
        if (eventRun !== id) {
            eventRun = id;
            const saved = JSON.parse(localStorage.getItem('swarm.events') || 'null');
            eventRows = saved?.id === id && Array.isArray(saved.rows) ? saved.rows : [];
        }
        const after = eventRows.at(-1)?.sequence ?? 0;
        const [row, events] = await Promise.all([core('status', {run_id: id}), core('events', {run_id: id, after})]);
        if (selected !== id || page !== 'active') return;
        eventRows.push(...events);
        eventRows = eventRows.slice(-200);
        if (events.length) localStorage.setItem('swarm.events', JSON.stringify({id, rows: eventRows}));
        const latestModel = eventRows.findLast(event => event.event_type === 'MODEL_CALL_STARTED');
        const latest = eventRows.findLast(event => observedStage[event.event_type]);
        const first = eventRows.find(event => event.event_type === 'MISSION_EXECUTION_STARTED');
        const elapsed = row.resources?.elapsed_seconds ?? (first && active(row)
            ? Math.max(0, Math.floor((Date.now() - new Date(first.occurred_at)) / 1000)) : null);
        const telemetry = row.telemetry;
        get('active-state').replaceChildren(
            make('h2', titleFor(row)), make('p', labelFor(row) + ' · ' + modeFor(row.mode)),
            factsFor([
                [tr('Стадия', 'Stage'), latest && tr(...observedStage[latest.event_type])],
                [tr('Последняя модель', 'Last model'), latestModel?.actor],
                [tr('Текущий Todo', 'Current task'), latest?.todo_id?.split(':').at(-1)],
                [tr('Последняя операция', 'Last operation'), eventRows.findLast(event => event.operation)?.operation],
                [tr('Время', 'Elapsed'), elapsed == null ? null : `${elapsed} s`],
                [tr('Остаток лимита', 'Remaining budget'), elapsed == null || !row.budget_seconds || !active(row)
                    ? null : `${Math.max(0, Math.floor(row.budget_seconds - elapsed))} s`],
                ['CPU', telemetry?.cpu_percent == null ? null : `${telemetry.cpu_percent}%`],
                ['RAM', telemetry?.available_ram_bytes == null ? null : `${(telemetry.available_ram_bytes / 2**30).toFixed(1)} GiB ${tr('доступно', 'available')}`],
                ['VRAM', telemetry?.gpu_used_mib == null ? null : `${telemetry.gpu_used_mib} MiB`]
            ]), diagnostic({status: row, events: eventRows}));
        get('active-events').replaceChildren(...eventRows.filter(event => observedStage[event.event_type]).map(event =>
            make('li', [new Date(event.occurred_at).toLocaleTimeString(language), tr(...observedStage[event.event_type]),
                event.operation, event.verdict && statusLabel(event.verdict)].filter(Boolean).join(' · '))));
    } finally { refreshing = false; }
}

async function show(next) {
    page = next;
    const version = ++generation;
    const body = panel(tr(...screens[next]));
    for (const link of all('.nav-btn'))
        link.classList.toggle('active', link.dataset.view === next);
    try {
        if (next === 'new') await newMission(body);
        else if (next === 'active') {
            const status = make('div'); status.id = 'active-state';
            const events = make('ol', undefined, 'desktop-timeline'); events.id = 'active-events';
            body.append(status,
                button(tr('Запросить остановку', 'Stop run'), async () => {
                    const id = selected;
                    if (id && window.confirm(tr('Остановить запуск ', 'Stop run ') + id + '?')) {
                        const response = await core('stop', {run_id: id});
                        notify(response.result.status === 'STOP_REQUESTED'
                            ? tr('Запрошена остановка', 'Stop requested') : response.result.status);
                    }
                }),
                button(tr('Открыть результат', 'Open result'), () => show('results')), events);
            await refreshActive();
        } else if (next === 'history') {
            await refreshActive();
            const history = make('div', undefined, 'desktop-history');
            for (const row of runs) {
                const card = button(titleFor(row), () => { chooseRun(row.run_id); return show(active(row) ? 'active' : 'results'); });
                card.append(make('small', labelFor(row) + ' · ' + modeFor(row.mode)));
                history.append(card);
            }
            body.append(history);
        } else if (next === 'results') {
            if (!selected) { body.append(make('p', tr('Выберите запуск в истории.', 'Choose a run from history.'))); return; }
            const id = selected;
            const result = await core('result', {run_id: id});
            body.append(make('h2', result.objective || id),
                make('p', statusLabel(result.terminal_status) || tr('Результат готовится', 'Preparing result')),
                make('p', modeFor(result.mode)));
            body.append(factsFor([
                [tr('Состояние миссии', 'Durable mission state'), statusLabel(result.durable_state)],
                [tr('Завершённые задачи', 'Completed tasks'), (result.completed_work ?? []).length],
                [tr('Изменённые файлы', 'Changed files'), (result.changed_files ?? []).join(', ')],
                [tr('Публичные тесты', 'Public tests'), result.public_verification && statusLabel(result.public_verification.status)],
                [tr('Независимая проверка', 'Independent assurance'), statusLabel(result.independent_verification)
                    || tr('Не подтверждена', 'Unconfirmed')],
                [tr('Решение Judge', 'Judge decision'), statusLabel(result.judge)],
                [tr('Длительность', 'Duration'), result.runtime_seconds == null ? null : `${result.runtime_seconds} s`]
            ]), diagnostic(result));
            const viewer = make('pre', '', 'desktop-data');
            const artifactLabels = {
                accepted_diff: ['Принятая заплатка', 'Accepted patch'], public_diff: ['Публично проверенная заплатка', 'Publicly verified patch'],
                diagnostic_diff: ['Диагностическая заплатка', 'Diagnostic patch'], receipt: ['Квитанция', 'Receipt'],
                summary: ['Сводка', 'Summary'], resources: ['Ресурсы', 'Resources'],
                public_verification: ['Протокол тестов', 'Test report']
            };
            for (const {kind, sha256} of result.artifacts || []) {
                if (!sha256) continue;
                const label = artifactLabels[kind] ? tr(...artifactLabels[kind]) : kind;
                body.append(button(label, async () => {
                    viewer.textContent = await invoke('preview', {runId: id, kind});
                }), button(tr('Сохранить · ', 'Export · ') + label, () => invoke('export', {runId: id, kind})));
                if (['accepted_diff', 'public_diff'].includes(kind))
                    viewer.textContent = await invoke('preview', {runId: id, kind});
            }
            body.append(viewer);
        } else if (next === 'settings') {
            const result = make('div');
            body.append(make('p', tr('LocalExecute Core и Python установлены локально.',
                'LocalExecute Core and Python use the local host installation.')),
                button(tr('English', 'Русский'), () => {
                    language = language === 'en' ? 'ru' : 'en';
                    localStorage.setItem('localexecute.language', language);
                    renderChrome();
                    return show('settings');
                }),
                button('Doctor', async () => output(result, await core('doctor'))),
                button('Setup', async () => output(result, await core('setup'))), result);
        } else if (next === 'projects') {
            body.append(make('p', tr('Поддерживается профиль Python stdlib + pytest. Допуск задаёт владелец в локальном реестре.',
                'Python stdlib + pytest is supported. The owner grants admission through the local registry.')));
            for (const project of await core(next)) body.append(make('h2', project.project_id),
                make('p', project.repository), diagnostic(project));
        } else body.append(diagnostic(await core(next)));
    } catch (error) {
        if (version === generation) body.append(make('p', String(error), 'empty-info'));
    }
}
get('theme-button').remove();
get('mode-watermark').textContent = '';
get('backend-label').textContent = 'Core';
get('clock-label').remove();
function renderChrome() {
    document.documentElement.lang = language;
    const nav = document.querySelector('.primary-nav');
    get('new-task-btn').after(nav);
    nav.setAttribute('aria-label', tr('Разделы приложения', 'Application sections'));
    nav.replaceChildren(...Object.entries(screens).map(([key, title]) => {
        const link = button(tr(...title), () => show(key), 'nav-btn');
        link.dataset.view = key;
        return link;
    }));
    get('new-task-btn').textContent = tr('Новая миссия', 'New mission');
    get('new-task-btn').onclick = () => show('new');
    get('side-runtime').textContent = 'LocalExecute Core';
    listing();
}
renderChrome();
show(selected ? 'active' : 'new');
setInterval(() => refreshActive().catch(error => { get('connection-label').textContent = String(error); }), 4000);
