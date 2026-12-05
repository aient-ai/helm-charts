// Run a child process from inside a node:test test, bounded only by the test runner.
//
// spawnSync, execSync and execFileSync block the event loop, so the runner's --test-timeout can
// neither fail the test nor stop the child; a per-call `timeout:` was the only bound, and it is a
// second clock that fails on a busy machine. On 2026-10-12 three contracts died at their 5 s limit
// at a load average of 14 to 28 while their work took 5.03 s.
//
// Here the child gets the test's abort signal. When the runner times the test out or cancels it,
// node:test aborts that signal and the child is killed; a `detached: true` child leads its own
// process group, and the whole group is killed. Nothing else bounds it, by design: where
// the runner has no --test-timeout, the CI job's own limit does. A call that must assert on a
// timeout of its own keeps spawnSync with an inline `// timeout-asserted: <why>` marker
// (contract: bounded-spawn-contract.test.mjs). A new sync call without one fails the ratchet
// scripts/quality/unbounded-sync-spawn.mjs, unless it says why on its line: `// sync-child: <reason>`.
//
// Call these inside a test, not at module level or in a before hook: a hook's signal is not
// aborted when the run times out (measured 2026-10-12).
import { spawn } from 'node:child_process'

function contextSignal(t) {
  if (!(t?.signal instanceof AbortSignal)) {
    throw new TypeError('run-bounded: pass the test context as the first argument, from inside a test')
  }
  return t.signal
}

// Like spawnSync: resolves { pid, status, signal, stdout, stderr, output, error } and never rejects
// for a non-zero exit. `error` is set when the program could not be started (ENOENT and the like).
// Rejects only when the test's signal aborts.
// onClose settles lifetime ownership after close, or immediately if no child started (pid undefined).
export function run(t, file, args = [], options = {}) {
  const signal = contextSignal(t)
  if ('timeout' in options) throw new TypeError('run-bounded: the test runner bounds this call; drop `timeout`')
  const { input, encoding = 'utf8', stdio: _ignored, onClose, ...spawnOptions } = options
  return new Promise((resolve, reject) => {
    if (signal.aborted) {
      reject(signal.reason)
      onClose?.({ pid: undefined, status: null, signal: null })
      return
    }
    const stdout = []
    const stderr = []
    let child
    try {
      child = spawn(file, args, { ...spawnOptions, signal, stdio: ['pipe', 'pipe', 'pipe'] })
    } catch (error) {
      const empty = decode([], encoding)
      resolve({ pid: undefined, status: null, signal: null, stdout: empty, stderr: empty, output: [null, empty, empty], error })
      onClose?.({ pid: undefined, status: null, signal: null })
      return
    }
    let startError
    const abort = () => {
      if (spawnOptions.detached && Number.isSafeInteger(child.pid) && child.pid > 1) {
        try { process.kill(-child.pid, 'SIGKILL') } catch {}
      }
      // Node removes its abort listener at child exit, before shared output pipes necessarily close.
      reject(signal.reason)
    }
    signal.addEventListener('abort', abort, { once: true })
    child.stdout.on('data', chunk => stdout.push(chunk))
    child.stderr.on('data', chunk => stderr.push(chunk))
    child.stdin.on('error', () => {}) // a child that exits without reading its input
    child.on('error', error => {
      if (signal.aborted) reject(signal.reason ?? error)
      else startError = error
    })
    child.on('close', (status, exitSignal) => {
      signal.removeEventListener('abort', abort)
      // Abort rejects the result before process exit. Lifecycle owners may separately await close.
      onClose?.({ pid: child.pid, status, signal: exitSignal })
      if (signal.aborted) return
      const out = decode(stdout, encoding)
      const err = decode(stderr, encoding)
      resolve({
        pid: child.pid,
        status: startError ? null : status,
        signal: exitSignal,
        stdout: out,
        stderr: err,
        output: [null, out, err],
        error: startError,
      })
    })
    if (input !== undefined) child.stdin.end(input)
    else child.stdin.end()
  })
}

// Like execFileSync: resolves stdout, and rejects with an error carrying status, signal, stdout
// and stderr when the program fails or exits non-zero.
export async function runOk(t, file, args = [], options = {}) {
  return succeeded(file, args, await run(t, file, args, options))
}

// For callers that remove owned fixtures after a run: cancellation also joins physical pipe closure.
export async function runAndWaitForClose(t, file, args = [], options = {}) {
  let confirmClose
  const closed = new Promise(resolve => { confirmClose = resolve })
  const pending = run(t, file, args, {
    ...options,
    onClose: event => { confirmClose(); options.onClose?.(event) },
  })
  // Keep validation outside finally: a rejected argument never dispatched a child or promised close.
  try { return await pending } finally { await closed }
}

export async function runOkAndWaitForClose(t, file, args = [], options = {}) {
  return succeeded(file, args, await runAndWaitForClose(t, file, args, options))
}

/** runOk's verdict on a `run` result: its stdout, or the error runOk throws. Shared by wrappers of `run`. */
export function succeeded(file, args, result) {
  if (result.error || result.status !== 0) {
    const detail = result.error ? result.error.message : `exit ${result.status ?? result.signal}`
    const error = new Error(`${file} ${args.join(' ')}: ${detail}\n${result.stderr}`)
    Object.assign(error, { status: result.status, signal: result.signal, stdout: result.stdout, stderr: result.stderr })
    throw error
  }
  return result.stdout
}

// Like execSync: runs a command line with /bin/sh -c.
export function sh(t, command, options = {}) {
  return runOk(t, '/bin/sh', ['-c', command], options)
}

function decode(chunks, encoding) {
  const buffer = Buffer.concat(chunks)
  return encoding === 'buffer' || encoding === null ? buffer : buffer.toString(encoding)
}
