#!/usr/bin/env python3
"""
rewind.py — a bytecode VM for a tiny language, with an *omniscient* (time-travel) debugger.

The idea: most debuggers only go forward. When you overshoot a bug you restart and
guess a better breakpoint. This VM makes every instruction reversible: each step
records the exact inverse operations needed to undo it, so execution can be scrubbed
backwards and forwards like a video.

That unlocks queries a normal debugger can't answer directly:

    why <var>          -> which instruction last wrote this variable, and on what source line
    timeline <var>     -> every value the variable has ever held, with step numbers
    search <var op v>  -> jump to the first moment in history where a predicate became true
    blame <n>          -> which step produced output line n
    back / rcont       -> reverse-step, and reverse-continue to the previous breakpoint

Usage:
    python3 rewind.py                 # run the built-in guided demo
    python3 rewind.py prog.rew        # run a program
    python3 rewind.py prog.rew -i     # run a program under the interactive debugger
"""

from __future__ import annotations

import sys
from dataclasses import dataclass, field
from typing import Any, Callable

MAX_STEPS = 2_000_000
MISSING = object()  # sentinel: variable did not exist before a write


# ─────────────────────────────────────────────────────────────────────────────
# 1. Lexer
# ─────────────────────────────────────────────────────────────────────────────

KEYWORDS = {"let", "if", "else", "while", "fn", "return", "print", "true", "false", "nil"}
OPERATORS = ["<=", ">=", "==", "!=", "<", ">", "=", "+", "-", "*", "/", "%",
             "(", ")", "{", "}", ","]


@dataclass
class Tok:
    kind: str
    value: Any
    line: int


def tokenize(src: str) -> list[Tok]:
    toks: list[Tok] = []
    i, line = 0, 1
    while i < len(src):
        c = src[i]
        if c == "\n":
            line += 1
            i += 1
        elif c in " \t\r":
            i += 1
        elif c == "#":
            while i < len(src) and src[i] != "\n":
                i += 1
        elif c.isdigit():
            j = i
            while j < len(src) and (src[j].isdigit() or src[j] == "."):
                j += 1
            text = src[i:j]
            toks.append(Tok("num", float(text) if "." in text else int(text), line))
            i = j
        elif c == '"':
            j, buf = i + 1, ""
            while j < len(src) and src[j] != '"':
                buf += src[j]
                j += 1
            toks.append(Tok("str", buf, line))
            i = j + 1
        elif c.isalpha() or c == "_":
            j = i
            while j < len(src) and (src[j].isalnum() or src[j] == "_"):
                j += 1
            word = src[i:j]
            toks.append(Tok(word if word in KEYWORDS else "ident", word, line))
            i = j
        else:
            for op in OPERATORS:
                if src.startswith(op, i):
                    toks.append(Tok(op, op, line))
                    i += len(op)
                    break
            else:
                raise SyntaxError(f"line {line}: unexpected character {c!r}")
    toks.append(Tok("eof", None, line))
    return toks


# ─────────────────────────────────────────────────────────────────────────────
# 2. Parser  (recursive descent -> tuple-based AST)
# ─────────────────────────────────────────────────────────────────────────────

class Parser:
    def __init__(self, toks: list[Tok]):
        self.toks = toks
        self.i = 0

    def peek(self) -> Tok:
        return self.toks[self.i]

    def next(self) -> Tok:
        t = self.toks[self.i]
        self.i += 1
        return t

    def accept(self, kind: str) -> Tok | None:
        if self.peek().kind == kind:
            return self.next()
        return None

    def expect(self, kind: str) -> Tok:
        t = self.next()
        if t.kind != kind:
            raise SyntaxError(f"line {t.line}: expected {kind!r}, got {t.kind!r}")
        return t

    def parse(self) -> list:
        stmts = []
        while self.peek().kind != "eof":
            stmts.append(self.statement())
        return stmts

    def block(self) -> list:
        self.expect("{")
        stmts = []
        while self.peek().kind != "}":
            stmts.append(self.statement())
        self.expect("}")
        return stmts

    def statement(self):
        t = self.peek()
        if t.kind == "let":
            self.next()
            name = self.expect("ident").value
            self.expect("=")
            return ("let", name, self.expression(), t.line)
        if t.kind == "print":
            self.next()
            return ("print", self.expression(), t.line)
        if t.kind == "return":
            self.next()
            if self.peek().kind in ("}", "eof"):
                return ("return", ("nil", None, t.line), t.line)
            return ("return", self.expression(), t.line)
        if t.kind == "if":
            self.next()
            cond = self.expression()
            then = self.block()
            els = self.block() if self.accept("else") else []
            return ("if", cond, then, els, t.line)
        if t.kind == "while":
            self.next()
            cond = self.expression()
            return ("while", cond, self.block(), t.line)
        if t.kind == "fn":
            self.next()
            name = self.expect("ident").value
            self.expect("(")
            params = []
            while self.peek().kind != ")":
                params.append(self.expect("ident").value)
                if not self.accept(","):
                    break
            self.expect(")")
            return ("fn", name, params, self.block(), t.line)
        # assignment or bare expression
        if t.kind == "ident" and self.toks[self.i + 1].kind == "=":
            name = self.next().value
            self.next()
            return ("assign", name, self.expression(), t.line)
        return ("exprstmt", self.expression(), t.line)

    def expression(self):
        return self.comparison()

    def comparison(self):
        node = self.additive()
        while self.peek().kind in ("<", ">", "<=", ">=", "==", "!="):
            op = self.next()
            node = ("bin", op.kind, node, self.additive(), op.line)
        return node

    def additive(self):
        node = self.term()
        while self.peek().kind in ("+", "-"):
            op = self.next()
            node = ("bin", op.kind, node, self.term(), op.line)
        return node

    def term(self):
        node = self.unary()
        while self.peek().kind in ("*", "/", "%"):
            op = self.next()
            node = ("bin", op.kind, node, self.unary(), op.line)
        return node

    def unary(self):
        if self.peek().kind == "-":
            op = self.next()
            return ("neg", self.unary(), op.line)
        return self.primary()

    def primary(self):
        t = self.next()
        if t.kind in ("num", "str"):
            return ("const", t.value, t.line)
        if t.kind == "true":
            return ("const", True, t.line)
        if t.kind == "false":
            return ("const", False, t.line)
        if t.kind == "nil":
            return ("const", None, t.line)
        if t.kind == "(":
            e = self.expression()
            self.expect(")")
            return e
        if t.kind == "ident":
            if self.peek().kind == "(":
                self.next()
                args = []
                while self.peek().kind != ")":
                    args.append(self.expression())
                    if not self.accept(","):
                        break
                self.expect(")")
                return ("call", t.value, args, t.line)
            return ("var", t.value, t.line)
        raise SyntaxError(f"line {t.line}: unexpected token {t.kind!r}")


# ─────────────────────────────────────────────────────────────────────────────
# 3. Compiler  (AST -> flat bytecode, each instruction tagged with a source line)
# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class Instr:
    op: str
    arg: Any
    line: int

    def __str__(self) -> str:
        return f"{self.op}{' ' + repr(self.arg) if self.arg is not None else ''}"


@dataclass
class Program:
    code: list[Instr]
    functions: dict[str, tuple[int, list[str]]]
    source_lines: list[str]


class Compiler:
    def __init__(self, source: str):
        self.code: list[Instr] = []
        self.functions: dict[str, tuple[int, list[str]]] = {}
        self.source_lines = source.splitlines()

    def emit(self, op: str, arg: Any = None, line: int = 0) -> int:
        self.code.append(Instr(op, arg, line))
        return len(self.code) - 1

    def compile(self, stmts: list) -> Program:
        for s in stmts:
            self.stmt(s)
        self.emit("HALT", None, len(self.source_lines))
        return Program(self.code, self.functions, self.source_lines)

    def stmt(self, node):
        kind = node[0]
        if kind == "let" or kind == "assign":
            _, name, expr, line = node
            self.expr(expr)
            self.emit("STORE", name, line)
        elif kind == "print":
            _, expr, line = node
            self.expr(expr)
            self.emit("PRINT", None, line)
        elif kind == "exprstmt":
            _, expr, line = node
            self.expr(expr)
            self.emit("POP", None, line)
        elif kind == "return":
            _, expr, line = node
            self.expr(expr)
            self.emit("RET", None, line)
        elif kind == "if":
            _, cond, then, els, line = node
            self.expr(cond)
            jz = self.emit("JZ", None, line)
            for s in then:
                self.stmt(s)
            if els:
                jmp = self.emit("JMP", None, line)
                self.code[jz].arg = len(self.code)
                for s in els:
                    self.stmt(s)
                self.code[jmp].arg = len(self.code)
            else:
                self.code[jz].arg = len(self.code)
        elif kind == "while":
            _, cond, body, line = node
            top = len(self.code)
            self.expr(cond)
            jz = self.emit("JZ", None, line)
            for s in body:
                self.stmt(s)
            self.emit("JMP", top, line)
            self.code[jz].arg = len(self.code)
        elif kind == "fn":
            _, name, params, body, line = node
            skip = self.emit("JMP", None, line)
            self.functions[name] = (len(self.code), params)
            for s in body:
                self.stmt(s)
            self.emit("CONST", None, line)   # implicit `return nil`
            self.emit("RET", None, line)
            self.code[skip].arg = len(self.code)
        elif kind == "nil":
            self.emit("CONST", None, node[2])
        else:
            raise SyntaxError(f"cannot compile statement {kind!r}")

    def expr(self, node):
        kind = node[0]
        if kind == "const":
            self.emit("CONST", node[1], node[2])
        elif kind == "nil":
            self.emit("CONST", None, node[2])
        elif kind == "var":
            self.emit("LOAD", node[1], node[2])
        elif kind == "neg":
            self.expr(node[1])
            self.emit("NEG", None, node[2])
        elif kind == "bin":
            _, op, left, right, line = node
            self.expr(left)
            self.expr(right)
            self.emit("BIN", op, line)
        elif kind == "call":
            _, name, args, line = node
            for a in args:
                self.expr(a)
            self.emit("CALL", (name, len(args)), line)
        else:
            raise SyntaxError(f"cannot compile expression {kind!r}")


# ─────────────────────────────────────────────────────────────────────────────
# 4. The reversible VM
#
# Every step appends a Step record holding closures that exactly undo its effect.
# Because the operand stack, the frame stack, variable writes and emitted output
# are the *only* mutable state, capturing inverses for those four is sufficient
# to make execution bidirectional.
# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class Frame:
    name: str
    vars: dict
    ret_pc: int


@dataclass
class Step:
    index: int
    pc: int
    instr: Instr
    depth: int
    undo: list[Callable[[], None]]
    writes: list[tuple[str, Any, Any]] = field(default_factory=list)
    output: str | None = None


def truthy(v: Any) -> bool:
    return not (v is None or v is False or v == 0 or v == "")


def fmt(v: Any) -> str:
    if v is None:
        return "nil"
    if v is True:
        return "true"
    if v is False:
        return "false"
    return str(v)


class VM:
    def __init__(self, prog: Program):
        self.prog = prog
        self.code = prog.code
        self.functions = prog.functions
        self.pc = 0
        self.stack: list[Any] = []
        self.frames: list[Frame] = [Frame("<main>", {}, -1)]
        self.output: list[str] = []
        self.history: list[Step] = []
        self.halted = False

    # ---- helpers ----------------------------------------------------------

    @property
    def index(self) -> int:
        """How many steps have been executed — our position on the timeline."""
        return len(self.history)

    def lookup(self, name: str, line: int) -> Any:
        frame = self.frames[-1]
        if name in frame.vars:
            return frame.vars[name]
        if name in self.frames[0].vars:
            return self.frames[0].vars[name]
        raise NameError(f"line {line}: undefined variable {name!r}")

    @staticmethod
    def binop(op: str, a: Any, b: Any, line: int) -> Any:
        if op == "+":
            return a + b
        if op == "-":
            return a - b
        if op == "*":
            return a * b
        if op == "/":
            if b == 0:
                raise ZeroDivisionError(f"line {line}: division by zero")
            return a // b if isinstance(a, int) and isinstance(b, int) else a / b
        if op == "%":
            return a % b
        return {"<": a < b, ">": a > b, "<=": a <= b, ">=": a >= b,
                "==": a == b, "!=": a != b}[op]

    # ---- forward execution ------------------------------------------------

    def step(self) -> bool:
        if self.halted or self.pc >= len(self.code):
            self.halted = True
            return False

        ins = self.code[self.pc]
        pc0 = self.pc
        self.pc += 1
        undo: list[Callable[[], None]] = []
        writes: list[tuple[str, Any, Any]] = []
        out: str | None = None
        op, arg = ins.op, ins.arg

        if op == "CONST":
            self.stack.append(arg)
            undo.append(lambda: self.stack.pop())

        elif op == "LOAD":
            self.stack.append(self.lookup(arg, ins.line))
            undo.append(lambda: self.stack.pop())

        elif op == "STORE":
            value = self.stack.pop()
            frame = self.frames[-1]
            old = frame.vars.get(arg, MISSING)
            frame.vars[arg] = value
            writes.append((arg, old, value))

            def undo_store(frame=frame, name=arg, old=old, value=value):
                if old is MISSING:
                    frame.vars.pop(name, None)
                else:
                    frame.vars[name] = old
                self.stack.append(value)
            undo.append(undo_store)

        elif op == "BIN":
            b = self.stack.pop()
            a = self.stack.pop()
            self.stack.append(self.binop(arg, a, b, ins.line))

            def undo_bin(a=a, b=b):
                self.stack.pop()
                self.stack.append(a)
                self.stack.append(b)
            undo.append(undo_bin)

        elif op == "NEG":
            a = self.stack.pop()
            self.stack.append(-a)

            def undo_neg(a=a):
                self.stack.pop()
                self.stack.append(a)
            undo.append(undo_neg)

        elif op == "POP":
            v = self.stack.pop()
            undo.append(lambda v=v: self.stack.append(v))

        elif op == "JMP":
            self.pc = arg

        elif op == "JZ":
            v = self.stack.pop()
            if not truthy(v):
                self.pc = arg
            undo.append(lambda v=v: self.stack.append(v))

        elif op == "PRINT":
            v = self.stack.pop()
            out = fmt(v)
            self.output.append(out)

            def undo_print(v=v):
                self.output.pop()
                self.stack.append(v)
            undo.append(undo_print)

        elif op == "CALL":
            name, argc = arg
            if name not in self.functions:
                raise NameError(f"line {ins.line}: undefined function {name!r}")
            addr, params = self.functions[name]
            if argc != len(params):
                raise TypeError(f"line {ins.line}: {name} expects {len(params)} args, got {argc}")
            args = [self.stack.pop() for _ in range(argc)][::-1]
            self.frames.append(Frame(name, dict(zip(params, args)), self.pc))
            self.pc = addr
            writes.extend((p, MISSING, a) for p, a in zip(params, args))

            def undo_call(args=args):
                self.frames.pop()
                self.stack.extend(args)
            undo.append(undo_call)

        elif op == "RET":
            frame = self.frames.pop()
            self.pc = frame.ret_pc
            undo.append(lambda frame=frame: self.frames.append(frame))

        elif op == "HALT":
            self.halted = True

            def undo_halt():
                self.halted = False
            undo.append(undo_halt)

        else:
            raise RuntimeError(f"unknown opcode {op}")

        self.history.append(
            Step(len(self.history), pc0, ins, len(self.frames), undo, writes, out)
        )
        return not self.halted

    # ---- reverse execution ------------------------------------------------

    def step_back(self) -> bool:
        if not self.history:
            return False
        s = self.history.pop()
        for u in reversed(s.undo):
            u()
        self.pc = s.pc
        self.halted = False
        return True

    def run(self, limit: int = MAX_STEPS) -> None:
        while self.step():
            if self.index > limit:
                raise RuntimeError(f"step limit ({limit}) exceeded — infinite loop?")

    def goto(self, target: int) -> None:
        """Scrub the timeline to an absolute step index."""
        target = max(0, target)
        while self.index > target and self.step_back():
            pass
        while self.index < target and self.step():
            pass

    # ---- omniscient queries ----------------------------------------------

    def last_write(self, name: str) -> Step | None:
        for s in reversed(self.history):
            if any(w[0] == name for w in s.writes):
                return s
        return None

    def timeline(self, name: str) -> list[tuple[Step, Any, Any]]:
        out = []
        for s in self.history:
            for w_name, old, new in s.writes:
                if w_name == name:
                    out.append((s, old, new))
        return out

    def first_moment(self, name: str, op: str, value: Any) -> int | None:
        """Replay from the start; return the step index where the predicate first held."""
        saved = self.index
        self.goto(0)
        found = None
        while self.step():
            try:
                current = self.lookup(name, 0)
            except NameError:
                continue
            try:
                if self.binop(op, current, value, 0):
                    found = self.index
                    break
            except TypeError:
                continue
        self.goto(saved if found is None else found)
        return found

    def blame(self, output_index: int) -> Step | None:
        seen = -1
        for s in self.history:
            if s.output is not None:
                seen += 1
                if seen == output_index:
                    return s
        return None

    # ---- inspection -------------------------------------------------------

    def source_line(self, line_no: int) -> str:
        if 1 <= line_no <= len(self.prog.source_lines):
            return self.prog.source_lines[line_no - 1].strip()
        return ""

    def describe(self, s: Step) -> str:
        return (f"step {s.index:>5}  line {s.instr.line:>3}  "
                f"{str(s.instr):<18} | {self.source_line(s.instr.line)}")

    def state(self) -> str:
        frame = self.frames[-1]
        rows = [f"position : step {self.index}"
                f"{'  (halted)' if self.halted else ''}",
                f"frame    : {frame.name}  (depth {len(self.frames)})",
                f"locals   : " + (", ".join(f"{k}={fmt(v)}" for k, v in frame.vars.items()) or "-"),
                f"stack    : [" + ", ".join(fmt(v) for v in self.stack) + "]",
                f"output   : " + (" | ".join(self.output) or "-")]
        if len(self.frames) > 1:
            g = self.frames[0].vars
            rows.insert(3, "globals  : " + (", ".join(f"{k}={fmt(v)}" for k, v in g.items()) or "-"))
        return "\n".join(rows)


# ─────────────────────────────────────────────────────────────────────────────
# 5. Interactive debugger
# ─────────────────────────────────────────────────────────────────────────────

HELP = """\
commands
  run / r              execute forward until a breakpoint or the end
  step [n] / s         single-step forward
  back [n] / b         single-step *backwards*
  rcont                reverse-continue: rewind to the previous breakpoint hit
  goto <n>             scrub the timeline to absolute step n
  break <line>         toggle a breakpoint on a source line
  state / p            show current frame, stack and output
  why <var>            show the instruction that last wrote <var>
  timeline <var>       show every value <var> has ever held
  search <var> <op> <v>  jump to the first moment the predicate became true
  blame <n>            show which step produced output line n
  list                 show the source with the current line marked
  quit / q             exit
"""


class Debugger:
    def __init__(self, vm: VM):
        self.vm = vm
        self.breakpoints: set[int] = set()

    def current_line(self) -> int:
        if self.vm.pc < len(self.vm.code):
            return self.vm.code[self.vm.pc].line
        return -1

    def cont(self) -> None:
        while self.vm.step():
            if self.current_line() in self.breakpoints:
                return

    def rcont(self) -> None:
        while self.vm.step_back():
            if self.current_line() in self.breakpoints:
                return

    def parse_value(self, text: str) -> Any:
        for cast in (int, float):
            try:
                return cast(text)
            except ValueError:
                pass
        return {"true": True, "false": False, "nil": None}.get(text, text)

    def do(self, line: str) -> bool:
        parts = line.split()
        if not parts:
            return True
        cmd, args = parts[0], parts[1:]
        vm = self.vm

        if cmd in ("quit", "q"):
            return False
        elif cmd in ("help", "h", "?"):
            print(HELP)
        elif cmd in ("run", "r"):
            self.cont()
            print(vm.state())
        elif cmd in ("step", "s"):
            for _ in range(int(args[0]) if args else 1):
                if not vm.step():
                    break
            print(vm.describe(vm.history[-1]) if vm.history else "at start")
        elif cmd in ("back", "b"):
            for _ in range(int(args[0]) if args else 1):
                if not vm.step_back():
                    break
            print(f"rewound to step {vm.index}")
            print(vm.state())
        elif cmd == "rcont":
            self.rcont()
            print(vm.state())
        elif cmd == "goto":
            vm.goto(int(args[0]))
            print(vm.state())
        elif cmd == "break":
            n = int(args[0])
            self.breakpoints ^= {n}
            print(f"breakpoint {'set' if n in self.breakpoints else 'cleared'} on line {n}")
        elif cmd in ("state", "p"):
            print(vm.state())
        elif cmd == "why":
            s = vm.last_write(args[0])
            if s is None:
                print(f"{args[0]!r} has never been written")
            else:
                _, old, new = next(w for w in s.writes if w[0] == args[0])
                shown = "(new)" if old is MISSING else fmt(old)
                print(vm.describe(s))
                print(f"   {args[0]}: {shown} -> {fmt(new)}")
        elif cmd == "timeline":
            entries = vm.timeline(args[0])
            if not entries:
                print(f"{args[0]!r} has never been written")
            for s, old, new in entries:
                shown = "(new)" if old is MISSING else fmt(old)
                print(f"  step {s.index:>5}  line {s.instr.line:>3}  {shown} -> {fmt(new)}")
        elif cmd == "search":
            name, op, raw = args[0], args[1], args[2]
            found = vm.first_moment(name, op, self.parse_value(raw))
            if found is None:
                print("predicate never held")
            else:
                print(f"first true at step {found}")
                print(vm.state())
        elif cmd == "blame":
            s = vm.blame(int(args[0]))
            print(vm.describe(s) if s else "no such output line")
        elif cmd == "list":
            here = self.current_line()
            for n, text in enumerate(vm.prog.source_lines, 1):
                mark = "->" if n == here else ("*" if n in self.breakpoints else "  ")
                print(f"{mark}{n:>3} | {text}")
        else:
            print(f"unknown command {cmd!r} — type 'help'")
        return True

    def repl(self) -> None:
        print(HELP)
        while True:
            try:
                line = input("(rewind) ")
            except (EOFError, KeyboardInterrupt):
                print()
                return
            try:
                if not self.do(line):
                    return
            except Exception as exc:
                print(f"error: {exc}")


# ─────────────────────────────────────────────────────────────────────────────
# 6. Front end
# ─────────────────────────────────────────────────────────────────────────────

def build(source: str) -> Program:
    return Compiler(source).compile(Parser(tokenize(source)).parse())


DEMO_SOURCE = '''\
# Find which n <= 12 has the longest Collatz sequence.
fn collatz_len(n) {
  let steps = 0
  while n != 1 {
    if n % 2 == 0 {
      n = n / 2
    } else {
      n = 3 * n + 1
    }
    steps = steps + 1
  }
  return steps
}

let best = 0
let best_n = 0
let i = 1
while i <= 12 {
  let len = collatz_len(i)
  if len > best {
    best = len
    best_n = i
  }
  i = i + 1
}
print best_n
print best
'''


def demo() -> None:
    prog = build(DEMO_SOURCE)
    vm = VM(prog)
    dbg = Debugger(vm)

    def banner(text: str) -> None:
        print(f"\n\033[1m── {text} " + "─" * max(0, 62 - len(text)) + "\033[0m")

    print("\033[1mrewind — time-travel debugging demo\033[0m")
    print(f"compiled {len(prog.code)} instructions from "
          f"{len(prog.source_lines)} lines of source")

    banner("run the program forward to completion")
    vm.run()
    print(f"executed {vm.index} instructions")
    print("output:", " | ".join(vm.output))

    banner("why does best_n hold its final value?")
    dbg.do("why best_n")

    banner("every value best has ever held")
    dbg.do("timeline best")

    banner("jump to the first moment best exceeded 7")
    dbg.do("search best > 7")

    banner("step backwards from there — the debugger runs in reverse")
    for _ in range(4):
        s = vm.history[-1]
        print("  " + vm.describe(s))
        vm.step_back()
    print(f"  now parked at step {vm.index}")

    banner("scrub forward to the end — state is fully restored")
    vm.goto(MAX_STEPS)
    print(vm.state())

    banner("which step produced output line 1?")
    dbg.do("blame 1")
    print("\nTry it yourself:  python3 rewind.py demo.rew -i")


def main(argv: list[str]) -> int:
    args = [a for a in argv[1:] if not a.startswith("-")]
    flags = {a for a in argv[1:] if a.startswith("-")}

    if not args:
        demo()
        return 0

    with open(args[0]) as fh:
        source = fh.read()
    try:
        vm = VM(build(source))
    except SyntaxError as exc:
        print(f"syntax error: {exc}", file=sys.stderr)
        return 1

    if "-i" in flags or "--interactive" in flags:
        Debugger(vm).repl()
        return 0

    try:
        vm.run()
    except Exception as exc:
        print(f"runtime error: {exc}", file=sys.stderr)
        return 1
    for line in vm.output:
        print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
