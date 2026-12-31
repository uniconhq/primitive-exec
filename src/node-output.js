// Loaded before a JavaScript or TypeScript program. Its standard output and
// standard error are pipes, and what Node writes to one that is full waits in
// the program's own memory, which counts toward its limit, and is lost when it
// exits. With this Node waits instead, as every other language's runtime does.
// Node has no public option for it. It is done when the program first uses
// either, since making the streams takes 5 ms. A worker thread's have no
// handle: it writes through the main thread's. Only exec's pipes are FIFOs:
// those a program makes for its child are sockets, which it may never read, so
// a child of it must not wait there.
'use strict';
const fs = require('fs');
for (const [name, fd] of [['stdout', 1], ['stderr', 2]]) {
  const found = Object.getOwnPropertyDescriptor(process, name);
  if (!found?.get || !found.configurable) continue;
  Object.defineProperty(process, name, {
    ...found,
    get() {
      Object.defineProperty(process, name, found);
      const stream = process[name];
      try {
        if (fs.fstatSync(fd).isFIFO()) stream._handle?.setBlocking?.(true);
      } catch {
        // It stays as Node made it.
      }
      return stream;
    },
  });
}
