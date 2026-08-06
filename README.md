# rewind

A bytecode VM for a small language, with a debugger that runs **backwards**.

## The idea

Ordinary debuggers only move forward. When you overshoot the moment a bug happened,
you restart the process and guess a better breakpoint. That guessing loop is the
actual cost of debugging — not the stepping.

`rewind` removes it. Every instruction the VM executes records the exact inverse
operations needed to undo it, so execution becomes a scrubbable timeline. You can
run to the end, see a wrong answer, and walk backwards from the failure to its cause.

Once execution is bidirectional and fully journaled, you get queries a conventional
debugger can't answer directly:

| command | question it answers |
|---|---|
| `why <var>` | *Which instruction last wrote this, and on what source line?* |
| `timeline <var>` | *Every value this variable has ever held.* |
| `search <var> <op> <v>` | *Jump to the first moment this predicate became true.* |
| `blame <n>` | *Which step produced output line n?* |
| `back` / `rcont` | Reverse-step; reverse-continue to the **previous** breakpoint hit. |
| `goto <n>` | Scrub the timeline to any absolute step. |

## Quick start

```bash
python3 rewind.py                 # guided demo — no dependencies
python3 rewind.py demo.rew        # just run a program
python3 rewind.py demo.rew -i     # run it under the time-travel debugger
python3 test_rewind.py            # verify the reversibility invariants
```

## Sample session

```
(rewind) run
output   : 9 | 19

(rewind) why best_n
step  1473  line  22  STORE 'best_n'     | best_n = i
   best_n: 7 -> 9

(rewind) timeline best
  step     2  line  15  (new) -> 0
  step    71  line  21  0 -> 1
  step   241  line  21  1 -> 7
  step   620  line  21  7 -> 8
  step   973  line  21  8 -> 16
  step  1471  line  21  16 -> 19

(rewind) search best > 7
first true at step 621
locals   : best=8, best_n=3, i=6, len=8
```

That last frame is the interesting one: `best` has already been updated to 8 but
`best_n` is still 3, one statement stale. In a forward-only debugger you'd have to
know in advance that step 621 was worth stopping at.

## How reversal works

The VM has exactly four pieces of mutable state: the operand stack, the frame stack,
variable bindings, and emitted output. Capturing an inverse for each is therefore
sufficient to make any instruction undoable.

Each executed instruction appends a `Step` record holding closures that restore the
prior state:

| instruction | effect | recorded inverse |
|---|---|---|
| `CONST` / `LOAD` | push | pop |
| `STORE` | pop, bind name | rebind old value (or delete if new), push value back |
| `BIN` | pop b, pop a, push r | pop r, push a, push b |
| `PRINT` | pop, append to output | drop last output, push value back |
| `CALL` | pop args, push frame | pop frame, push args back |
| `RET` | pop frame | push frame back |

The program counter needs no closure — each `Step` stores the `pc` it began at, so
reversal restores it directly. This is what makes jumps and loops reverse for free.

Writes are also recorded structurally (`name`, `old`, `new`) rather than only as
closures, which is what powers `why` and `timeline` without a second pass.

**Cost model.** The journal is O(1) per step in space, so history grows linearly with
instructions executed rather than with heap size — the usual approach of snapshotting
whole states would be far heavier. The trade-off is that `search` replays from step 0,
since predicates aren't indexed.

## Correctness

The whole design rests on one invariant:

> For any program and any step *n*, the state reached by running forward to *n* is
> identical to the state reached by overshooting and rewinding back to *n*.

`test_rewind.py` checks this against four programs (including recursive `fib`, which
exercises deeply nested call frames) by snapshotting every piece of mutable state at
every step, then randomly scrubbing 200 times per program and comparing:

```
reversibility invariants
  ok  collatz     2147 steps  output=9 19
  ok  fib         4626 steps  output=0 1 1 2 3 5 8 13 21 34 55
  ok  nested       222 steps  output=45
  ok  strings       63 steps  output=ab!!!!
all checks passed
```

It also asserts that a full rewind restores a pristine initial state, that replaying
afterwards reproduces identical output, and that `step` / `step_back` are exact
inverses at every position.

## The language

Small on purpose — the debugger is the point.

```
fn collatz_len(n) {
  let steps = 0
  while n != 1 {
    if n % 2 == 0 { n = n / 2 } else { n = 3 * n + 1 }
    steps = steps + 1
  }
  return steps
}
print collatz_len(27)
```

Integers, floats, strings, booleans, `nil`; arithmetic and comparison; `if`/`else`,
`while`, first-class recursion, `print`, `#` comments. Variables are function-scoped,
and `/` is integer division when both operands are integers.

## Layout

```
rewind.py        lexer -> parser -> compiler -> reversible VM -> debugger REPL
test_rewind.py   property tests for the reversibility invariant
demo.rew         Collatz search (the worked example above)
fib.rew          recursive fibonacci — stresses frame reversal
```

No third-party dependencies; standard library only, Python 3.10+.

## Known limits

- History is unbounded — long-running programs grow memory linearly. A ring buffer
  with periodic snapshots would bound it at the cost of exact early history.
- `search` is O(total steps) because it replays rather than consulting an index.
- No block scoping, arrays, or closures; adding a heap would require journaling
  mutations to it as well.
