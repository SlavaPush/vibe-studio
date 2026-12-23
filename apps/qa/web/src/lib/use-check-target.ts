import { useState } from 'react'
import { ENVIRONMENTS, type EnvironmentName, type Overview, type Target } from '@/api/types'
import { readyTarget } from '@/lib/describe'

export function useCheckTarget(overview: Overview, writable: boolean, catalog?: { environment?: EnvironmentName }) {
  const { environments } = overview
  const [build, setBuild] = useState<{ name: EnvironmentName; target: Target | null; changed?: boolean } | undefined>(() => {
    if (!catalog) return
    const name = catalog.environment ?? ENVIRONMENTS.find((item) => readyTarget(environments, item)) ?? ENVIRONMENTS[0]
    return { name, target: readyTarget(environments, name) }
  })
  const testSha = catalog && overview.saved[0]?.test_sha
  const [test, setTest] = useState<{ sha?: string; changed?: boolean }>({ sha: testSha })
  const environment = build?.name ?? ''
  const target = writable ? readyTarget(environments, environment) : null

  if (build && !build.changed && (!target || target.version_no !== build.target?.version_no || target.commit_sha !== build.target.commit_sha)) {
    setBuild({ ...build, changed: true })
  }
  if (!test.changed && test.sha !== testSha) setTest(test.sha ? { ...test, changed: true } : { sha: testSha })

  return {
    environment, build, test, target, testSha,
    changed: build?.changed || test.changed,
    chooseEnvironment: (name: EnvironmentName | '') => {
      if (name !== environment) setBuild(name ? { name, target: readyTarget(environments, name) } : undefined)
    },
    accept: () => {
      if (build && target) setBuild({ name: build.name, target })
      if (testSha) setTest({ sha: testSha })
    },
  } as const
}
