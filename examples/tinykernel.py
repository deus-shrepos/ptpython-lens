"""A small curio/tinyloop-style kernel used to test the Flow and Objects views."""
import heapq
import types
from collections import deque


@types.coroutine
def trap(kind, *args):
    return (yield (kind, *args))


async def sleep(seconds):
    await trap("sleep", seconds)


async def spawn(coro):
    return await trap("spawn", coro)


async def join(task):
    return await trap("join", task)


class Task:
    def __init__(self, coro, tid):
        self.coro = coro
        self.tid = tid
        self.state = "ready"
        self.send_value = None
        self.result = None
        self.waiters = []


class Kernel:
    def __init__(self):
        self.ready = deque()
        self.sleeping = []
        self.clock = 0.0
        self.next_id = 1

    def spawn(self, coro):
        task = Task(coro, self.next_id)
        self.next_id += 1
        self.ready.append(task)
        return task

    def run(self, coro):
        main = self.spawn(coro)
        while self.ready or self.sleeping:
            if not self.ready:
                wake_at, _, task = heapq.heappop(self.sleeping)
                self.clock = wake_at
                task.state = "ready"
                self.ready.append(task)
            task = self.ready.popleft()
            task.state = "running"
            try:
                kind, *args = task.coro.send(task.send_value)
            except StopIteration as stop:
                self.finish(task, stop.value)
                continue
            self.handle(task, kind, args)
        return main.result

    def handle(self, task, kind, args):
        task.send_value = None
        if kind == "sleep":
            task.state = "sleeping"
            heapq.heappush(self.sleeping, (self.clock + args[0], task.tid, task))
        elif kind == "spawn":
            task.send_value = self.spawn(args[0])
            task.state = "ready"
            self.ready.append(task)
        elif kind == "join":
            child = args[0]
            if child.state == "done":
                task.send_value = child.result
                self.ready.append(task)
            else:
                task.state = "joining"
                child.waiters.append(task)

    def finish(self, task, result):
        task.state = "done"
        task.result = result
        for waiter in task.waiters:
            waiter.send_value = result
            waiter.state = "ready"
            self.ready.append(waiter)


async def worker(n):
    await sleep(n)
    return n * 10


async def main():
    child = await spawn(worker(2))
    mine = await worker(1)
    theirs = await join(child)
    return mine + theirs
