import type { OrcaWorkerApi } from 'orca/worker'
import { dispatch } from './bridge.mjs'

export default function activate(orca: OrcaWorkerApi): void {
  orca.panels.handle('offload.rpc', (input) => dispatch(input))
}
