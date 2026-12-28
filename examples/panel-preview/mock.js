// Scripted snapshots for the preview, in the exact shape GET /api/plugins/foreman/pipeline returns (what
// foreman/panel_api.py produces from pipeline.json). Each scenario is a list of steps; a step is a snapshot, or
// { off: true } for a backend that answers 404 (Foreman not enabled for the profile), or { down: true } for one that
// fails after answering (the panel keeps the last answer and says "reconnecting…").
(function () {
  'use strict'

  function iso(minutesAgo) { return new Date(Date.now() - minutesAgo * 60000).toISOString() }

  function station(name, status, detail, minutesAgo, extra) {
    return Object.assign({ name: name, status: status, detail: detail || '', at: minutesAgo == null ? null : iso(minutesAgo) }, extra || {})
  }

  function item(o) {
    var number = o.number == null ? null : o.number
    var kind = number == null ? 'branch' : 'pr'
    return {
      id: o.repo + (kind === 'pr' ? '#pr:' + number : '#branch:' + o.branch),
      repo: o.repo,
      root: '/home/dev/' + o.repo.split('/')[1],
      target: {
        kind: kind, number: number, branch: o.branch, title: o.title,
        url: kind === 'pr' ? 'https://github.com/' + o.repo + '/pull/' + number : null
      },
      head: 'a1b2c3d4e5f60718293a4b5c6d7e8f9012345678',
      stage: o.stage,
      stages: o.stages,
      bounces: o.bounces || 0,
      max_bounces: 3,
      updated: iso(o.updated || 0),
      ci: o.ci || '',
      events: (o.events || []).map(function (e) { return { at: iso(e[0]), text: e[1] } })
    }
  }

  // What foreman/inbox.py says of these samples. The real answer is Python's; this only gives them its shape.
  function place(o) {
    var st = {}
    o.stages.forEach(function (s) { st[s.name] = s.status })
    if (o.stage === 'merged' || o.stage === 'rejected') return ['history', o.stage]
    if (st.gate === 'fail') return ['blocked', 'gate']
    if (st.review === 'fail') return ['blocked', 'review']
    if (o.target.kind !== 'pr') return ['moving', 'branch']
    return st.gate === 'pass' ? ['yours', 'ready'] : ['moving', 'not_inspected']
  }

  function snap(items, problem, more) {
    more = more || {}
    var counts = { yours: 0, blocked: 0, moving: 0, history: 0, later: 0, trials: 0 }
    var SAID = { merged: 'merged by you, from Foreman', rejected: 'closed on GitHub, not merged', gate: 'blocked by the gate', review: 'blocked by the review', branch: 'no pull request yet',
      ready: 'ready for your decision', not_inspected: 'its present commit was not inspected' }
    var unread = 0
    items.forEach(function (i) {
      var at = place(i)
      i.view = at[0]; i.why = at[1]; i.later = at[1] === 'ready' && (more.later || []).indexOf(i.target.number) >= 0
      if (i.target.kind === 'pr' && !i.ci) i.ci = 'CI passing'
      i.trials = (more.trials || []).indexOf(i.repo) >= 0
      i.said = SAID[i.why]; i.at = i.updated
      counts[i.trials ? 'trials' : i.later ? 'later' : i.view] += 1
      if (i.why === 'not_inspected') unread += 1
    })
    var asks = more.asks || []
    var unchecked = more.unchecked || []
    var total = counts.yours + asks.length + (more.choices || 0)
    var sure = !problem && !unread && !unchecked.length
    var said = total ? total + (total === 1 ? ' thing needs' : ' things need') + ' your decision' : 'Nothing needs your decision' + (sure ? '' : ' as far as Foreman knows')
    if (problem && problem !== 'missing') said = 'Foreman cannot read its own state (' + problem + '): it does not know what waits for you'
    else if (sure) said += ' \u00b7 checked just now'
    else {
      if (unread) said += ' \u00b7 ' + unread + ' open pull request' + (unread === 1 ? '' : 's') + ' not inspected'
      if (unchecked.length) said += ' \u00b7 ' + unchecked.length + (unchecked.length === 1 ? ' repository' : ' repositories') + ' not checked on GitHub'
    }
    var out = { version: 1, items: items, problem: problem || null, inbox: { total: total, sentence: said, headline: said.split(' \u00b7 ')[0], detail: said.split(' \u00b7 ').slice(1).join(' \u00b7 '), counts: counts, asks: asks.length, not_inspected: unread,
      checked_age: sure ? 20 : null, unchecked: unchecked, certain: sure, problem: problem && problem !== 'missing' ? problem : null } }
    if (asks.length) out.asks = asks
    return out
  }

  var REVIEWER = 'openrouter/qwen3-coder'

  // ── (3) one change down the whole line ──────────────────────────────────────────────────────────────────────────
  function story(step) {
    var base = { repo: 'acme/scheduler', number: 6, branch: 'feat/iso-weeks', title: 'Parse ISO week dates in the scheduler' }
    var opened = [9, 'Agent opened pull request #6']
    var gatePass = [8, 'Gate passed: no skipped, deleted or weakened tests']
    var bounced = [6, 'Review asked for changes: 2 blocking, 1 high. Bounced back to the agent (1/3)']
    var fixed = [3, 'Agent pushed a fix; the gate passed again']
    var reviewPass = [1, 'Review by ' + REVIEWER + ' passed: no blocking findings']
    var steps = [
      { stage: 'gate', updated: 9, stages: [station('gate', 'pending', 'Checking the diff against main', 9), station('review', 'pending'), station('owner', 'pending'), station('merge', 'pending')], events: [opened] },
      { stage: 'review', updated: 8, stages: [station('gate', 'pass', 'Clean: 4 files, 2 tests added', 8), station('review', 'pending', 'Second model is reading the diff', 8, { model: REVIEWER }), station('owner', 'pending'), station('merge', 'pending')], events: [opened, gatePass] },
      { stage: 'bounced', bounces: 1, updated: 6, stages: [station('gate', 'pass', 'Clean: 4 files, 2 tests added', 8), station('review', 'fail', '2 blocking, 1 high: week 53 off by one in parse_iso_week()', 6, { model: REVIEWER }), station('owner', 'pending'), station('merge', 'pending')], events: [opened, gatePass, bounced] },
      { stage: 'review', bounces: 1, updated: 3, stages: [station('gate', 'pass', 'Clean after the fix: 5 files, 3 tests added', 3), station('review', 'pending', 'Second pass on the new head', 3, { model: REVIEWER }), station('owner', 'pending'), station('merge', 'pending')], events: [opened, gatePass, bounced, fixed] },
      { stage: 'awaiting_owner', bounces: 1, updated: 1, stages: [station('gate', 'pass', 'Clean after the fix: 5 files, 3 tests added', 3), station('review', 'pass', 'No blocking findings; 1 note on naming', 1, { model: REVIEWER }), station('owner', 'pending', 'Merge or reject: your call', 1), station('merge', 'pending')], events: [opened, gatePass, bounced, fixed, reviewPass] },
      { stage: 'merged', bounces: 1, updated: 0, stages: [station('gate', 'pass', 'Clean after the fix: 5 files, 3 tests added', 3), station('review', 'pass', 'No blocking findings; 1 note on naming', 1, { model: REVIEWER }), station('owner', 'approved', 'Approved by you', 0), station('merge', 'done', 'squash', 0)], events: [opened, gatePass, bounced, fixed, reviewPass, [0, 'You approved; merged by squash']] }
    ]
    return snap([item(Object.assign({}, base, steps[step]))])
  }

  // ── (2) blocked at the gate ─────────────────────────────────────────────────────────────────────────────────────
  function blocked() {
    return snap([item({
      repo: 'acme/billing', number: 9, branch: 'fix/rounding', title: 'Fix rounding of partial refunds', stage: 'gate', updated: 1,
      stages: [station('gate', 'fail', '1 blocker: test-skipped in tests/test_refunds.py:9', 1), station('review', 'pending'), station('owner', 'pending'), station('merge', 'pending')],
      events: [[4, 'Agent ran git commit'], [1, 'Gate blocked the commit: test skipped in tests/test_refunds.py:9']]
    })])
  }

  // ── (4) several at once (one repository: the panel offers commands only then) ─────────────────────────────────────────────────────────────────────────────────────────
  function several(more) {
    return snap([
      item({ repo: 'acme/app', number: 3, branch: 'chore/deps', title: 'Bump the date library', stage: 'merged', updated: 240,
        stages: [station('gate', 'pass', '', 300), station('review', 'skipped', 'Review not requested', 300), station('owner', 'approved', '', 240), station('merge', 'done', 'squash', 240)],
        events: [[240, 'Merged by squash']] }),
      item({ repo: 'acme/app', number: 9, branch: 'fix/rounding', title: 'Fix rounding of partial refunds', stage: 'gate', updated: 2,
        stages: [station('gate', 'fail', '1 blocker: test-skipped in tests/test_refunds.py:9', 2), station('review', 'pending'), station('owner', 'pending'), station('merge', 'pending')],
        events: [[2, 'Gate blocked the commit: test skipped in tests/test_refunds.py:9']] }),
      item({ repo: 'acme/app', number: 14, branch: 'feat/rate-limit', title: 'Rate-limit the export endpoint', stage: 'review', updated: 1,
        stages: [station('gate', 'pass', 'Clean', 3), station('review', 'pending', 'Second model is reading the diff', 1, { model: REVIEWER }), station('owner', 'pending'), station('merge', 'pending')],
        events: [[3, 'Gate passed'], [1, 'Review started']] }),
      item({ repo: 'acme/app', number: 12, branch: 'feat/tz', title: 'Store every schedule in UTC', stage: 'awaiting_owner', updated: 5, bounces: 1,
        stages: [station('gate', 'pass', 'Clean', 30), station('review', 'pass', 'No blocking findings', 6, { model: REVIEWER }), station('owner', 'pending', 'Merge or reject: your call', 5), station('merge', 'pending')],
        events: [[40, 'Agent opened pull request #12'], [20, 'Bounced back once: missing DST test'], [6, 'Review passed'], [5, 'Waiting for you']] }),
      item({ repo: 'acme/app', number: null, branch: 'feat/retry-backoff', title: 'Retry failed jobs with exponential backoff', stage: 'bounced', updated: 4, bounces: 2,
        stages: [station('gate', 'pass', 'Clean', 12), station('review', 'fail', '1 blocking: retries never stop on a permanent error', 4, { model: REVIEWER }), station('owner', 'pending'), station('merge', 'pending')],
        events: [[25, 'Bounced back (1/3): no jitter'], [4, 'Bounced back (2/3): retries never stop on a permanent error']] }),
      item({ repo: 'acme/app', number: 4, branch: 'feat/dark-mode', title: 'Dark mode for the settings page', stage: 'rejected', updated: 600,
        stages: [station('gate', 'pass', '', 700), station('review', 'notes', '3 notes', 650, { model: REVIEWER }), station('owner', 'rejected', 'Rejected by you: out of scope', 600), station('merge', 'skipped')],
        events: [[600, 'Rejected with reasons posted on the pull request']] }),
      item({ repo: 'acme/app', number: 17, branch: 'feat/csv', title: 'Export the report as CSV', stage: 'ready', updated: 90, ci: 'CI failing (1 of 3)',
        stages: [station('gate', 'pass', 'Clean', 95), station('review', 'pending'), station('owner', 'pending'), station('merge', 'pending')],
        events: [[95, 'Gate passed']] })
    ], null, more)
  }

  // ── (12) nothing to decide, with a long history: known, and not known ───────────────────────────────────────────
  function quiet(step) {
    var done = []
    for (var n = 1; n <= 60; n++) {
      done.push(item({ repo: 'acme/app', number: n, branch: 'feat/' + n, title: 'Finished change ' + n, stage: 'merged', updated: n * 300,
        stages: [station('gate', 'pass'), station('review', 'pass'), station('owner', 'approved'), station('merge', 'done')], events: [] }))
    }
    if (!step) return snap(done)
    return snap([item({ repo: 'acme/app', number: 71, branch: 'feat/import', title: 'Import schedules from a file', stage: 'gate', updated: 3,
      stages: [station('gate', 'pending'), station('review', 'pending'), station('owner', 'pending'), station('merge', 'pending')], events: [] })].concat(done), null,
    { unchecked: [{ repo: 'acme/app', why: 'gh did not answer' }] })
  }

  // ── (5) the edges ───────────────────────────────────────────────────────────────────────────────────────────────
  function edges(step) {
    if (step === 1) return snap([], 'unreadable')
    if (step === 2) return { off: true }
    return snap([
      item({ repo: 'a-very-long-organisation-name/an-even-longer-repository-name-for-the-monorepo', number: 123456,
        branch: 'feature/JIRA-12345-refactor-the-entire-payment-reconciliation-pipeline-to-use-the-new-ledger',
        title: 'Refactor the entire payment reconciliation pipeline to use the new double-entry ledger, migrate the historical data, and remove the legacy batch job that nobody remembers writing',
        stage: 'review', updated: 2,
        stages: [station('gate', 'pass', 'Clean: 87 files, 41 tests added', 4), station('review', 'error', 'The reviewer model timed out after 120 s', 2, { model: 'some-provider/an-extremely-long-model-identifier-preview-2026-11' }), station('owner', 'pending'), station('merge', 'pending')],
        events: [[4, 'Gate passed'], [2, 'Review error: the reviewer model timed out after 120 s']] }),
      item({ repo: 'acme/web', number: null, branch: 'fix/<script>alert(1)</script>', title: '<img src=x onerror="alert(1)"> **not markdown** — shown as text',
        stage: 'gate', updated: 1,
        stages: [station('gate', 'fail', '2 blockers: check-changed in package.json:12; secret in .env.example:3', 1), station('review', 'pending'), station('owner', 'pending'), station('merge', 'pending')],
        events: [[1, 'Gate blocked the push: <b>the check entry point changed</b>']] })
    ])
  }

  // ── (6) what the real app did: a review that failed at merge time (no bounce), then the backend dropping ─────────
  function realApp(step) {
    if (step === 1) return { down: true } // a profile/connection switch or a gateway restart: the REST call fails
    var failed = item({ repo: 'acme/app', number: 21, branch: 'feat/export', title: 'Export schedules as iCal', updated: 2,
      stage: step === 2 ? 'bounced' : 'review', // step 3: a state file from before the fix, same reading
      stages: [station('gate', 'pass', 'Clean: 3 files, 1 test added', 9), station('review', 'fail', '1 blocking: the export skips all-day events', 2, { model: REVIEWER }), station('owner', 'pending'), station('merge', 'refused', 'The review found blocking problems', 2)],
      events: [[9, 'Gate passed'], [2, 'You asked to merge; the review found 1 blocking problem'], [2, 'Merge refused: the review found blocking problems']] })
    return snap([failed, several().items[1], several().items[3]])
  }

  // ── (7) commands: one working, one to read, the day's others (chat-1 is the preview's chat) ──────────────────────
  function commands(step) {
    function run(id, command, state, elapsed, output, read) {
      return { id: id + id + id, command: command, sessions: ['chat-1'], state: state, elapsed: elapsed, read: !!read, cut: false,
        headline: output.split('\n')[0], output: output }
    }
    var review = ['Foreman review of PR #12: NOTES (openrouter/qwen3-coder)',
      '  MEDIUM src/schedule.py:41 — The DST gap is tested only for Europe', '  LOW src/schedule.py:12 — Unused import'].join('\n')
    var list = [
      step === 0 ? run('a1b2', '/foreman review 12', 'running', 42, '') : run('a1b2', '/foreman review 12', 'done', 68, review),
      run('c3d4', '/foreman merge 9 --repo acme/app', 'failed', 4, 'Foreman failed: TimeoutError: gh did not answer.', step > 1),
      run('e5f6', '/foreman', 'done', 3, 'acme/app · main\n1 pull request waiting for you', true)
    ]
    return Object.assign(several(), { commands: list })
  }

  // ── (10) the second step of a merge ─────────────────────────────────────────────────────────────────────────────
  function confirms(step) {
    var card = { number: 12, repo: 'acme/app', title: 'Store every schedule in UTC', head: 'a1b2c3d4e5f60718293a4b5c6d7e8f9012345678', base: 'main',
      method: 'squash', ci: step ? 'CI failing (1 of 3)' : 'CI passing', closes: ['#8'], unreviewed: '', notes: [],
      review: [
        { state: 'passed', line: 'Second-model review of this commit: PASS WITH NOTES.', notes: ['LOW src/schedule.py:12 — Unused import'], findings: [], can: false, first: false },
        { state: 'none', line: 'No second model has reviewed this change.', notes: [], findings: [], can: true, first: true },
        { state: 'blocked', line: 'The second-model review blocks this change (each quote checked against the diff):', notes: [], can: false, first: false, all: true,
          findings: [{ severity: 'BLOCKING', file: 'tests/test_schedule.py', line: 41, title: 'The exact time is not asserted any more',
            why: 'It passes for any time of the day.', quote: 'assert job.next_run', fix: 'Compare it with the exact time again.' }] }
      ][step] }
    return Object.assign(several(), { commands: [{ id: 'a1b2c3d4e5f7', command: '/foreman merge 12 --repo acme/app', sessions: ['chat-1'], state: 'confirm',
      elapsed: 41, headline: '', output: '', cut: false, read: false, options: [], card: card }] })
  }

  // ── (8) a command that cannot tell its repository ───────────────────────────────────────────────────────────────
  function asks() {
    return Object.assign(snap([], null, { choices: 1 }), { commands: [{ id: 'a1b2c3d4e5f6', command: '/foreman review', sessions: ['chat-1'],
      state: 'choose', elapsed: 0, headline: 'Which repository is `/foreman review` for?', output: '', cut: false, read: false,
      options: ['/home/dev/cart', '/home/dev/billing', '/home/dev/work/app', '/home/dev/old/app'] }] })
  }

  window.__PREVIEW_SCENARIOS__ = [
    { id: 1, name: 'Empty', steps: [snap([])] },
    { id: 2, name: 'Blocked at the gate', steps: [blocked()] },
    { id: 3, name: 'Gate → review → bounce → owner → merged', steps: [0, 1, 2, 3, 4, 5].map(story) },
    { id: 4, name: 'Several changes', steps: [several({ later: [17] })] },
    { id: 5, name: 'Long text, corrupt file, backend off', steps: [0, 1, 2].map(edges) },
    { id: 6, name: 'Failed review at merge, then reconnecting', steps: [0, 1, 2].map(realApp) },
    { id: 7, name: 'Commands: working, to read, read', steps: [0, 1, 2].map(commands) },
    { id: 8, name: 'Which repository?', steps: [asks()] },
    { id: 9, name: 'Where: here, another repository, none', steps: [0, 1, 2].map(function () { return several() }) },
    { id: 10, name: 'Merge: confirm, without review', steps: [0, 1].map(confirms) },
    { id: 11, name: 'The views: for you, repository, one change', steps: [several({ asks: [{ id: 'bf281514:1', root: '/home/dev/app' }], later: [17] })] },
    { id: 12, name: 'Nothing waits: known, not known', steps: [0, 1].map(quiet) },
    { id: 13, name: 'First use: a second model or not', steps: [snap([])] }
  ]
  // What `plugin.foreman.read` answers in scenario 11; elsewhere it is not there.
  window.__PREVIEW_READ__ = function (scenario, asked) {
    if (asked.what === 'offer') return { what: 'offer', problem: null, age: 0, ask: scenario === 13 }
    if (scenario !== 11 && asked.what === 'waiting') return { what: 'waiting', problem: null, age: 0, more: 0, changes: [], put_off: [], allows: [] }
    if (scenario !== 11) return null
    var now = new Date().toISOString()
    function reason(rule, label, file, line, message, fix) {
      return { rule: rule, label: label, file: file, line: line, message: message, fix: fix, marked: false, id: null }
    }
    var deleted = reason('test-deleted', 'test file deleted', 'tests/test_checkout.py', null, 'The branch deletes this test file.', 'Restore it, or move its tests to another file under tests/.')
    var check = reason('check-changed', 'check entry point changed', 'package.json', 12, '"test" now runs vitest --passWithNoTests', 'Put the command back as it is on main.')
    if (asked.what === 'settings') return { what: 'settings', problem: null, age: 0,
      auto_review: { value: 'off', choices: ['merge', 'finish', 'off'] }, max_bounces: { value: 3, used: 3, min: 1, max: 10, hermes: null }, review_minutes: { value: 3, chosen: 0, max: 30 },
      reviewer: { name: 'openrouter / qwen3-coder', same_model: false, source: 'task', notes: [], provider: 'openrouter', model: 'qwen3-coder', pick: { chosen: false, model: true, provider: true } },
      notify: { on: true, destination: 'telegram (your Telegram home channel)', valid: true, last: { kind: 'ready', about: 'acme/app#pr:12', age: 812, sent: true, why_not: null } }, can_save: true }
    if (asked.what === 'repositories') return { what: 'repositories', problem: null, age: 0, repositories: [
      { path: '/home/dev/app', name: 'app', why: 'this session', current: true, waiting: 2 },
      { path: '/home/dev/billing', name: 'billing', why: 'recent', current: false, waiting: 1 },
      { path: '/home/dev/cart', name: 'cart', why: 'recent', current: false, waiting: 0 }] }
    if (asked.what === 'waiting') return { what: 'waiting', problem: null, age: 0, more: 0, changes: [], allows: [
      { id: 'bf281514', rule: 'test-skipped', label: 'test skipped or isolated', file: 'tests/test_sync.py', line: 41, message: '', marked_line: '@skip("needs a live gateway")  # foreman:' + 'allow',
        covers: 'It covers that marked line above that same test only: the line changed, or copied above another test, is checked again.', repository: 'app', slug: 'acme/app', path: '/home/dev/app', age: 360, current: true }] }
    if (asked.what === 'repository') return { what: 'repository', problem: null, age: 0, name: 'app', slug: 'acme/app', path: '/home/dev/app', github: null, trials: false, read_at: now,
      branch: { name: 'feat/tz', base: 'origin/main', commits: 3, uncommitted: 1, verdict: 'CLEAN', reasons: [], more: 0, problem: null },
      prs: [{ number: 12, title: 'Store every schedule in UTC', branch: 'feat/tz', url: 'https://github.com/acme/app/pull/12', draft: false, mergeable: 'MERGEABLE', ci: 'CI passing', closes: ['#8'], line: { stage: 'ready', text: '', stale: false } },
        { number: 9, title: 'Clean up the checkout', branch: 'chore/checkout', url: 'https://github.com/acme/app/pull/9', draft: false, mergeable: 'MERGEABLE', ci: 'CI failing (1 of 3)', closes: [], line: { stage: 'gate', text: '', stale: false, stages: [station('gate', 'fail', '2 blockers', 3)] } },
        { number: 15, title: 'Free shipping over 50, with a title long enough that it does not fit in one line of the pane', branch: 'feat/ship', url: 'https://github.com/acme/app/pull/15', draft: false, mergeable: 'UNKNOWN', ci: 'CI running', closes: ['#4', '#5'], line: null }],
      issues: [{ number: 21, title: 'An expired coupon gives no notice', url: 'https://github.com/acme/app/issues/21' }, { number: 24, title: 'Rounding in soles', url: 'https://github.com/acme/app/issues/24' }] }
    var blocked = asked.number === 9
    if (asked.what === 'rejection') return { what: 'rejection', problem: null, age: 0, number: asked.number, title: '', url: null, head: 'a1b2c3d4e5f60718293a4b5c6d7e8f9012345678', state: 'OPEN',
      verdict: blocked ? 'BLOCKED' : 'CLEAN', needs_note: !blocked, slug: 'acme/app', path: '/home/dev/app', read_at: now,
      before: '### Foreman: changes requested' + (blocked ? '\n\nForeman\'s deterministic check found 2 blocker(s) at `a1b2c3d`:\n\n- **test file deleted** `tests/test_checkout.py`\n- **check entry point changed** `package.json:12`' : ''),
      note_heading: '\n\n#### Note from the reviewer\n\n', after: '\n\n<sub>Posted with `/foreman reject` from Hermes Agent.</sub>' }
    return { what: 'change', problem: null, age: 0, number: asked.number || 12, branch: blocked ? 'chore/checkout' : 'feat/tz', title: blocked ? 'Clean up the checkout' : 'Store every schedule in UTC',
      url: 'https://github.com/acme/app/pull/' + (asked.number || 12), base: 'main', head: 'a1b2c3d4e5f60718293a4b5c6d7e8f9012345678', state: 'OPEN', draft: false, mergeable: 'MERGEABLE',
      ci: blocked ? 'CI failing (1 of 3)' : 'CI passing', closes: blocked ? [] : ['#8'], verdict: blocked ? 'BLOCKED' : 'CLEAN', reasons: blocked ? [deleted, check] : [], more: 0, slug: 'acme/app', path: '/home/dev/app', read_at: now,
      review: blocked ? null : { verdict: 'PASS WITH NOTES', detail: '1 note', model: 'openrouter / qwen3-coder', same_model: false, at: now, stale: false, error: null, more: 0,
        findings: [{ severity: 'LOW', file: 'src/schedule.py', line: 12, title: 'Unused import', why: 'pytz is imported and not used since the change to zoneinfo.', fix: 'Remove the import.' }] },
      line: { stage: blocked ? 'gate' : 'ready', text: '', stale: false, bounces: blocked ? 0 : 1, max_bounces: 3, updated: now,
        stages: blocked ? [station('gate', 'fail', '2 blockers', 3), station('review', 'pending'), station('owner', 'pending'), station('merge', 'pending')]
          : [station('gate', 'pass', 'Clean', 30), station('review', 'pass', '1 note', 12), station('owner', 'pending'), station('merge', 'pending')],
        events: blocked ? [{ at: now, text: 'Gate blocked the push: 2 blockers' }] : [{ at: now, text: 'Gate passed' }, { at: now, text: 'Review passed with 1 note' }] },
      waits: blocked ? [{ kind: 'verdict', text: 'it is BLOCKED.' }] : [] }
  }
  // What `plugin.foreman.where` answers in scenario 9; elsewhere it is not there, as on an older Foreman.
  window.__PREVIEW_WHERE__ = function (scenario, step) {
    if (scenario !== 9 && scenario !== 11 && scenario !== 12) return null
    var here = { path: '/home/dev/app', name: 'app', repository: '/home/dev/app' }
    if (scenario === 9 && step === 2) return { here: { path: '/home/dev', name: 'dev', repository: '' }, target: null, differs: false, ids: [], allow: 0 }
    if (scenario === 9 && step === 1) return { here: here, target: { path: '/home/dev/billing', name: 'billing', branch: 'main', why: 'pinned', pinned: true }, differs: true, ids: [], allow: 0 }
    return { here: here, target: { path: '/home/dev/app', name: 'app', branch: 'feat/tz', why: 'this session', pinned: false }, differs: false,
      ids: ['acme/app#pr:12', 'acme/app#pr:14', 'acme/app#pr:9', 'acme/app#pr:71'], allow: scenario === 11 ? 1 : 0 }
  }
  // Rebuilt on demand so relative times stay fresh.
  window.__PREVIEW_STEP__ = function (scenario, step) {
    if (scenario === 3) return story(step)
    if (scenario === 5) return edges(step)
    if (scenario === 6) return realApp(step)
    if (scenario === 7) return commands(step)
    return window.__PREVIEW_SCENARIOS__[scenario - 1].steps[step]
  }
})()
