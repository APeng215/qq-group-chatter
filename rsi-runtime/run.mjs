// One isolated session per call. No mounts, host functions, external modules or IO broker.
import { Monty } from '@pydantic/monty'
import { readFileSync } from 'node:fs'

const pool = await Monty.create({maxProcesses: 1, requestTimeout: 3})
try {
  const {source, inputs} = JSON.parse(readFileSync(0, 'utf8'))
  const values = []
  for (const payload of inputs) {
    const session = await pool.checkout({
      limits: {maxMemory: 16000000, maxFeedDurationSecs: 1, maxRecursionDepth: 128,
               maxTotalSleepSecs: 0, maxSuspensions: 8}
    })
    try {
      const value = await session.feedRun(source + '\ntransform(payload)', {inputs: {payload}})
      if (typeof value !== 'string' || value.length > 8192) throw Error('invalid return')
      values.push(value)
    } finally {
      await session.close()
    }
  }
  process.stdout.write(JSON.stringify({values}))
} catch (e) {
  process.stdout.write(JSON.stringify({error: String(e.name).slice(0, 60)}))
} finally {
  await pool.close()
}
