import { useState } from 'react'
import type { EnvironmentName, Overview, Target } from '@/api/types'
import { readyTarget } from '@/lib/describe'

export function useCheckTarget(overview: Overview, writable: boolean) {
  const [build, setBuild] = useState<{ name: EnvironmentName; target: Target | null; changed?: boolean }>()
  const [test, setTest] = useState<{ id: string; sha?: string; changed?: boolean }>()
  const environment = build?.name ?? ''
  const scenario = test?.id ?? ''
  const target = writable ? readyTarget(overview.environments, environment) : null
  const saved = writable && scenario ? overview.saved.find((item) => item.scenario_id === scenario) : undefined

  if (build && !build.changed && (!target || target.version_no !== build.target?.version_no || target.commit_sha !== build.target.commit_sha)) {
    setBuild({ ...build, changed: true })
  }
  if (test && !test.changed && (!saved?.test_sha || test.sha !== saved.test_sha)) {
    setTest({ ...test, changed: true })
  }

  return {
    environment, scenario, build, test, target, saved,
    changed: build?.changed || test?.changed,
    chooseEnvironment: (name: EnvironmentName | '') => {
      if (name !== environment) setBuild(name ? { name, target: readyTarget(overview.environments, name) } : undefined)
    },
    chooseScenario: (id: string) => {
      if (id !== scenario) setTest(id ? { id, sha: overview.saved.find((item) => item.scenario_id === id)?.test_sha } : undefined)
    },
    accept: () => {
      if (build && target) setBuild({ name: build.name, target })
      if (test && saved) setTest({ id: scenario, sha: saved.test_sha })
    },
  } as const
}
