// Directory entry point for the portable receiver suite. The SDK tests run inside Orca.
require('./admission.test.mjs')
require('./bridge.test.mjs')
require('./pull.test.mjs')
require('./contract.test.mjs')
if (process.features.typescript) require('./worker.test.ts')
else require('node:test').skip('worker.test.ts requires a Node build with TypeScript support')
