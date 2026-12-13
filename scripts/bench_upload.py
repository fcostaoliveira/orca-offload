#!/usr/bin/env python3
"""Time a revision's real send_upload and receiver through one local process per RPC."""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time


ROOT = Path(__file__).resolve().parents[1]
TARGET = ROOT / "target"
# Orca keeps the approved worker loaded. Start it once per benchmark, while the
# fake CLI still has to receive every JSON document through a fresh process argv.
FAKE = """#!/bin/sh
if [ "$1 $2" = "environment list" ]; then
  set -- plugin dev request /receiver offload.rpc --data '{"op":"environment"}'
fi
[ "$1 $2 $3 $4 $5 $6" = 'plugin dev request /receiver offload.rpc --data' ] || exit 2
exec curl -q --silent --show-error --noproxy '*' --unix-socket bench.sock \
  -H "Delay: $BENCH_DELAY" --data-binary "$7" http://localhost/
"""
SERVER = """import http from 'node:http'
import fs from 'node:fs'
import { syncBuiltinESMExports } from 'node:module'
import { createReceiver } from './receiver/bridge.mjs'
let syncCalls = 0, syncMs = 0, counts = {}
if (process.env.BENCH_FSYNC) {
  const sync = fs.fsyncSync
  fs.fsyncSync = fd => {
    const start = performance.now()
    sync(fd)
    syncMs += performance.now() - start
    syncCalls++
  }
  syncBuiltinESMExports()
}
http.createServer(async (req, res) => {
  const buffers = []
  for await (const part of req) buffers.push(part)
  await new Promise(resolve => setTimeout(resolve, Number(req.headers.delay)))
  try {
    const input = JSON.parse(Buffer.concat(buffers))
    if (input.op === 'begin') { syncMs = 0; syncCalls = 0; counts = {} }
    counts[input.op] = (counts[input.op] || 0) + 1
    if (input.op === 'environment') {
      res.end(JSON.stringify({ok:true,result:{environments:[{id:'bench',endpoints:[
        {kind:'websocket',endpoint:'ws://127.0.0.1:12345'}]}]}}))
      return
    }
    const result = createReceiver({ allowLoopback: true })(input)
    if (input.op === 'seal') fs.writeFileSync('operations.json', JSON.stringify(counts))
    if (process.env.BENCH_FSYNC && input.op === 'seal')
      console.error(`${syncCalls} fsyncs, ${syncMs.toFixed(1)} ms total`)
    res.end(JSON.stringify({ok:true,result:{name:'offload.rpc',result}}))
  } catch (e) {
    res.end(JSON.stringify({ok:false,error:{message:e.message}}))
  }
}).listen('bench.sock', () => console.log('ready'))
"""


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ref", default="HEAD")
    parser.add_argument("--receiver-ref", help="use receiver files from another revision for compatibility testing")
    parser.add_argument("--path", choices=["orca", "direct"], default="orca")
    parser.add_argument("--fsync-stats", action="store_true",
                        help="report combined receiver fsync time per upload on stderr")
    parser.add_argument("--workers", type=int, choices=range(1, 17),
                        help="compare concurrency limits in the private benchmark build")
    parser.add_argument("--mib", nargs="+", type=int, default=[1, 8, 64])
    parser.add_argument("--delay-ms", nargs="+", type=int, default=[0, 150, 400, 500])
    args = parser.parse_args()
    if any(n < 1 or n > 512 for n in args.mib) or any(n < 0 for n in args.delay_ms):
        parser.error("sizes must be 1..512 MiB and delays must be nonnegative")
    TARGET.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=TARGET, prefix="bench-upload-") as tmp:
        work = Path(tmp)
        # Build the same small entry point in a private copy of either revision.
        with subprocess.Popen(["git", "archive", args.ref], cwd=ROOT, stdout=subprocess.PIPE) as archive:
            subprocess.run(["tar", "-x", "-C", work], stdin=archive.stdout, check=True)
            if archive.wait():
                raise RuntimeError("git archive failed")
        pairing = work / "src/pairing.rs"
        if args.workers is not None:
            code = pairing.read_text()
            default = "const IN_FLIGHT: usize = 4;"
            if default not in code:
                parser.error("--workers requires the pipelined sender")
            pairing.write_text(code.replace(default, f"const IN_FLIGHT: usize = {args.workers};"))
        # Older releases predate the optional progress recorder.
        progress = ", &mut progress::Recorder::none()" if (work / "src/progress.rs").exists() else ""
        with pairing.open("a") as source:
            source.write("""
pub(crate) fn benchmark() -> Result<()> {
    let c = json!({"orca_environment":"bench","orca_receiver":"/receiver"});
    let uid = "0123456789abcdef0123456789abcdef";
    send_upload(&c, File::open(env::var("BENCH_PAYLOAD")?)?, uid%s).map(|_| ())
}
""" % progress)
        entry = work / "main.rs"
        entry.write_text(entry.read_text().replace("fn main() {", """fn main() {
    if env::var_os("BENCH_PAYLOAD").is_some() { pairing::benchmark().unwrap(); return; }"""))
        subprocess.run(["cargo", "build", "--release", "--locked"], cwd=work,
                       env=dict(os.environ, CARGO_TARGET_DIR=str(work / "target")), check=True)
        if args.receiver_ref:
            with subprocess.Popen(["git", "archive", args.receiver_ref, "receiver"], cwd=ROOT, stdout=subprocess.PIPE) as archive:
                subprocess.run(["tar", "-x", "-C", work], stdin=archive.stdout, check=True)
                if archive.wait():
                    raise RuntimeError("git archive receiver failed")
        fake = work / "orca"
        fake.write_text(FAKE)
        fake.chmod(0o700)
        payload = work / "payload"
        home = work / "home"
        home.mkdir(mode=0o700)
        env = dict(os.environ, HOME=str(home), ORCA_BIN=str(fake), ORCA_CLI_COMMAND=str(fake),
                   BENCH_PAYLOAD=str(payload), ORCA_OFFLOAD_NO_DIRECT="1" if args.path == "orca" else "0")
        if args.fsync_stats:
            env["BENCH_FSYNC"] = "1"
        (work / "server.mjs").write_text(SERVER)
        server = subprocess.Popen(["node", "server.mjs"], cwd=work, env=env,
                                  stdout=subprocess.PIPE, text=True)
        try:
            if server.stdout.readline().strip() != "ready":
                raise RuntimeError("benchmark receiver failed to start")
            measure(args, work, payload, home, env)
        finally:
            server.terminate()
            server.wait()


def measure(args, work, payload, home, env):
    print("revision,MiB,delay_ms,seconds,KiB/s", flush=True)
    for size in args.mib:
        with payload.open("wb") as stream:
            for _ in range(size):
                stream.write(os.urandom(1024 * 1024))
        for delay in args.delay_ms:
            start = time.monotonic()
            subprocess.run([work / "target/release/orca-offload"], cwd=work,
                           env=dict(env, BENCH_DELAY=str(delay)), check=True)
            elapsed = time.monotonic() - start
            counts = json.loads((work / "operations.json").read_text())
            if args.path == "direct" and counts != {"begin": 1, "environment": 1, "pull": 1, "seal": 1}:
                raise RuntimeError(f"expected a complete direct transfer, got {counts}")
            print(f"{args.ref},{size},{delay},{elapsed:.3f},{size * 1024 / elapsed:.1f}", flush=True)
            shutil.rmtree(home / ".orca-offload")


if __name__ == "__main__":
    main()
