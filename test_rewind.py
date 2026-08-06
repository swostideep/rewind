#!/usr/bin/env python3
"""
Property tests for the reversible VM.

The whole project rests on one invariant: for any program and any step index n,
the state reached by running *forward* to n must be identical to the state reached
by overshooting and rewinding *back* to n. If that ever fails, time travel is a lie.
"""

import random
import sys

from rewind import VM, build

PROGRAMS = {
    "collatz": open("demo.rew").read(),
    "fib": open("fib.rew").read(),
    "nested": """
fn outer(a) {
  let t = 0
  let j = 0
  while j < a {
    t = t + inner(j)
    j = j + 1
  }
  return t
}
fn inner(x) {
  if x % 3 == 0 { return x * 2 }
  return x
}
let total = outer(9)
print total
""",
    "strings": """
let msg = "ab"
let n = 0
while n < 4 {
  msg = msg + "!"
  n = n + 1
}
print msg
""",
}


def snapshot(vm: VM):
    """A comparable picture of every piece of mutable VM state."""
    return (
        vm.pc,
        list(vm.stack),
        [(f.name, dict(f.vars), f.ret_pc) for f in vm.frames],
        list(vm.output),
        vm.halted,
        vm.index,
    )


def check(name: str, source: str) -> None:
    prog = build(source)

    # Reference: forward-only snapshots of every step.
    ref_vm = VM(prog)
    forward = [snapshot(ref_vm)]
    while ref_vm.step():
        forward.append(snapshot(ref_vm))
    forward.append(snapshot(ref_vm))
    total = ref_vm.index

    # 1. full rewind returns to a pristine initial state
    vm = VM(prog)
    vm.run()
    while vm.step_back():
        pass
    assert snapshot(vm) == forward[0], f"{name}: full rewind did not restore initial state"

    # 2. re-running after a full rewind reproduces identical output
    vm.run()
    assert vm.output == ref_vm.output, f"{name}: replay after rewind diverged"

    # 3. random scrubbing — the core invariant
    rng = random.Random(1234)
    for _ in range(200):
        target = rng.randint(0, total)
        vm.goto(target)
        assert snapshot(vm) == forward[target], (
            f"{name}: state at step {target} differs when reached by scrubbing"
        )

    # 4. adjacent step/step_back pairs are exact inverses
    vm.goto(0)
    for i in range(min(total, 400)):
        before = snapshot(vm)
        vm.step()
        vm.step_back()
        assert snapshot(vm) == before, f"{name}: step/step_back not inverse at {i}"
        vm.step()

    print(f"  ok  {name:<9} {total:>6} steps  output={' '.join(ref_vm.output)[:40]}")


def main() -> int:
    print("reversibility invariants")
    for name, src in PROGRAMS.items():
        check(name, src)
    print("all checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
