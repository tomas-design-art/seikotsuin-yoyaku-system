// 担当の振替が断られたときの文の確かめ（node --test。lineNotice.test.mjs から読み込む）
//
// 画面の部品（PractitionerScheduleManager.tsx）をそのまま動かし、ボタンを押したあとに窓の中へ出る文を見る。
// 描画の道具のパッケージは入れていないので、React のうちこの部品が使う4つの関数だけを、下の mount で代わりに動かす。
import { after, before, test } from 'node:test';
import assert from 'node:assert/strict';
import { fileURLToPath } from 'node:url';
import { createServer } from 'vite';

const REFUSED = '振替先の施術者は、この時間帯にすでに予約があります';
const FAKES = '__practitionerScheduleManagerFakes';
const HOOKS = ['useState', 'useEffect', 'useCallback', 'useMemo'];

const practitioners = [{ id: 1, name: '見本 時田', is_active: true }, { id: 2, name: '見本 上田', is_active: true }];
const affected = (id, start) => ({
    reservation_id: id,
    patient_name: `見本 ${id}`,
    menu_name: null,
    start_time: `2027-01-08T${start}:00+09:00`,
    end_time: `2027-01-08T${start}:30+09:00`,
    transfer_candidates: [{ practitioner_id: 2, practitioner_name: '見本 上田', is_available: true }],
});
const refusal = () => Object.assign(new Error('Request failed'), { response: { status: 409, data: { detail: REFUSED } } });

let server;
let Manager;
const fakes = (globalThis[FAKES] = { react: {}, api: {} });

before(async () => {
    // この部品が読み込む2つ（React の関数・サーバーとの通信）だけを、下の代わりのものに差し替える
    const swaps = { "'react'": ['/fake-react', HOOKS, 'react'], "'../../api/client'": ['/fake-client', Object.keys(clinicApi()), 'api'] };
    server = await createServer({
        configFile: false,
        root: fileURLToPath(new URL('../../../', import.meta.url)),
        envDir: fileURLToPath(new URL('.', import.meta.url)), // 手元の .env を読まない
        logLevel: 'error',
        appType: 'custom',
        server: { middlewareMode: true, hmr: false, ws: false, watch: null },
        optimizeDeps: { noDiscovery: true, include: [] },
        plugins: [{
            name: 'fakes-for-this-screen',
            enforce: 'pre',
            transform(code, id) {
                if (!id.endsWith('/PractitionerScheduleManager.tsx')) return null;
                return Object.entries(swaps).reduce((text, [from, [to]]) => {
                    assert.ok(text.includes(`from ${from}`), `${from} の読み込みが見つからない`);
                    return text.replace(`from ${from}`, `from '${to}'`);
                }, code);
            },
            resolveId: (source) => (Object.values(swaps).some(([to]) => to === source) ? source : null),
            load(id) {
                const swap = Object.values(swaps).find(([to]) => to === id);
                return swap && swap[1].map((name) => `export const ${name} = (...a) => globalThis.${FAKES}.${swap[2]}.${name}(...a);`).join('\n');
            },
        }],
    });
    Manager = (await server.ssrLoadModule('/src/components/Settings/PractitionerScheduleManager.tsx')).default;
});

after(() => server?.close());

/** サーバーの代わり。影響を受ける予約は2件。 */
function clinicApi(over = {}) {
    const nothing = async () => ({ data: [] });
    return {
        getPractitioners: async () => ({ data: practitioners }),
        getPractitionerDefaults: nothing,
        updatePractitionerDefaults: nothing,
        getScheduleOverrides: nothing,
        createScheduleOverride: nothing,
        deleteScheduleOverride: nothing,
        getAffectedReservations: async () => ({ data: [affected(11, '10'), affected(12, '15')] }),
        transferReservation: async () => { throw refusal(); },
        getWeeklySchedules: nothing,
        getUnavailableTimes: nothing,
        createUnavailableTime: nothing,
        deleteUnavailableTime: nothing,
        getSettings: nothing,
        ...over,
    };
}

/** 部品を動かす。view() は今の画面（要素の木）、settle() は待っている通信が終わって画面が落ち着くまで待つ。 */
function mount(Component) {
    const cells = [];
    let at = 0;
    let effects = [];
    let tree;
    const same = (a, b) => a && b && a.length === b.length && a.every((value, i) => Object.is(value, b[i]));
    const memo = (make, deps) => {
        const i = at++;
        if (!cells[i] || !same(cells[i].deps, deps)) cells[i] = { deps, value: make() };
        return cells[i].value;
    };
    Object.assign(fakes.react, {
        useState(first) {
            const i = at++;
            cells[i] ??= { value: typeof first === 'function' ? first() : first };
            const cell = cells[i];
            return [cell.value, (next) => { cell.value = typeof next === 'function' ? next(cell.value) : next; }];
        },
        useMemo: memo,
        useCallback: (fn, deps) => memo(() => fn, deps),
        useEffect: (run, deps) => memo(() => { effects.push(run); }, deps),
    });
    const render = () => {
        at = 0;
        effects = [];
        tree = Component({});
        effects.forEach((run) => run());
    };
    render();
    return {
        view: () => tree,
        async settle() {
            for (let i = 0; i < 20; i++) {
                await new Promise((resolve) => setImmediate(resolve));
                render();
            }
        },
    };
}

function* walk(node) {
    if (Array.isArray(node)) {
        for (const child of node) yield* walk(child);
    } else if (node && typeof node === 'object') {
        yield node;
        yield* walk(node.props?.children);
    } else if (typeof node === 'string' || typeof node === 'number') {
        yield node;
    }
}
const textOf = (node) => [...walk(node)].filter((part) => typeof part !== 'object').join('');
const find = (node, match) => [...walk(node)].filter((part) => typeof part === 'object' && match(part));
const buttons = (node, label) => find(node, (part) => part.type === 'button' && textOf(part).includes(label));

/** 振替の窓（開いていなければ undefined）。 */
const dialog = (screen) => find(screen.view(), (part) => part.type === 'div' && /\bfixed inset-0\b/.test(part.props.className ?? ''))
    .find((part) => textOf(part).includes('影響予約の振替'));

async function openTransfer(screen) {
    find(screen.view(), (part) => part.type === 'input' && part.props.type === 'date')[0].props.onChange({ target: { value: '2027-01-08' } });
    await screen.settle();
    // 臨時休みの［登録］（時間帯休みの［登録］より前にある）
    buttons(screen.view(), '登録')[0].props.onClick();
    await screen.settle();
    assert.ok(dialog(screen), '振替の窓が開いていない');
}

async function press(screen, button) {
    button.props.onClick();
    await screen.settle();
}

async function start(t, over) {
    t.mock.timers.enable({ apis: ['setTimeout'] });
    fakes.api = clinicApi(over);
    const screen = mount(Manager);
    await screen.settle();
    await openTransfer(screen);
    return screen;
}

test('振替が断られたら、その文が窓の中に出て、時間がたっても消えない', async (t) => {
    const screen = await start(t);
    assert.equal(textOf(dialog(screen)).includes(REFUSED), false);
    await press(screen, buttons(dialog(screen), '振替する')[1]);
    t.mock.timers.tick(60_000);
    await screen.settle();

    const told = find(dialog(screen), (part) => part.props?.role === 'alert').map(textOf);
    assert.deepEqual(told, [REFUSED]);
    assert.equal(textOf(screen.view()).split(REFUSED).length - 1, 1, '窓の後ろには重ねて出さない');
    // 長い一覧でも目に入るよう、押した予約の枠の中に出す
    const card = find(dialog(screen), (part) => String(part.key) === '12')[0];
    assert.ok(textOf(card).includes(REFUSED));
});

test('断られた文は、窓を閉じると消え、開き直しても出ない（［閉じる］と × のどちらでも）', async (t) => {
    const screen = await start(t);
    for (const pick of [(node) => buttons(node, '閉じる')[0], (node) => buttons(node, '')[0]]) {
        await press(screen, buttons(dialog(screen), '振替する')[0]);
        assert.ok(textOf(dialog(screen)).includes(REFUSED));
        await press(screen, pick(dialog(screen)));
        assert.equal(dialog(screen), undefined);
        assert.equal(textOf(screen.view()).includes(REFUSED), false);
        await openTransfer(screen);
        assert.equal(textOf(dialog(screen)).includes(REFUSED), false);
    }
});

test('振替は済んだのに一覧を読み直せなかったとき、「失敗しました」と言わず、動かした予約だけ一覧から外す', async (t) => {
    let read = 0;
    const screen = await start(t, {
        transferReservation: async () => ({ data: { id: 21, status: 'CONFIRMED', patient: null, practitioner_name: '見本 上田' } }),
        getAffectedReservations: async () => {
            if (read++) throw new Error('Network Error');
            return { data: [affected(11, '10'), affected(12, '15')] };
        },
    });
    await press(screen, buttons(dialog(screen), '振替する')[0]);

    assert.equal(textOf(screen.view()).includes('振替に失敗しました'), false);
    assert.ok(textOf(screen.view()).includes('振替が完了しました'));
    assert.equal(textOf(dialog(screen)).includes('見本 11'), false);
    assert.ok(textOf(dialog(screen)).includes('見本 12'));
});

test('次の振替を押すと前の文は消え、成功の文は今までどおり出て3秒で消える', async (t) => {
    const answers = [() => { throw refusal(); }, () => ({ data: { id: 21, status: 'CONFIRMED', patient: null, practitioner_name: '見本 上田' } })];
    const screen = await start(t, { transferReservation: async () => answers.shift()() });
    await press(screen, buttons(dialog(screen), '振替する')[0]);
    assert.ok(textOf(dialog(screen)).includes(REFUSED));
    t.mock.timers.tick(3000);
    await press(screen, buttons(dialog(screen), '振替する')[0]);

    assert.equal(textOf(dialog(screen)).includes(REFUSED), false);
    assert.equal(textOf(dialog(screen)).includes('振替が完了しました'), false);
    assert.ok(textOf(screen.view()).includes('振替が完了しました'));
    t.mock.timers.tick(3000);
    await screen.settle();
    assert.equal(textOf(screen.view()).includes('振替が完了しました'), false);
});
