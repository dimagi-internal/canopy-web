import { useEffect, useState } from 'react'
import { Link, useParams } from 'react-router-dom'
import { StatusBadge, Loading } from 'canopy-ui/ui'
import { PageHeader } from '@/components/PageHeader'
import { listRecipes, type Recipe } from '@/api/recipes'
import { errorText } from '@/api/problem'
import { Td, Th, Tr } from '@/components/DataTable'
import { useScopedPath } from '@/lib/scopedLinks'
import { MetricValues, shortDate, specsFor } from './recipeParts'

/**
 * A workspace's recipes: one-off AI work captured so it can be run again
 * (docs/architecture/recipes.md). One row each, with how far it has been iterated
 * (its latest version and how many runs) and what its newest run scored, on the recipe's
 * own metrics (labelled and formatted as the recipe says, "—" where a run lacks one). The API lists
 * only the recipes the viewer's list lets them read.
 */
export default function RecipesPage() {
  const { workspace = '' } = useParams()
  const scoped = useScopedPath()
  const [rows, setRows] = useState<Recipe[] | null>(null)
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    let live = true
    setRows(null)
    setError(null)
    listRecipes()
      .then((r) => live && setRows(r.filter((x) => x.workspace === workspace)))
      .catch((e: unknown) => live && setError(errorText(e, 'Could not load recipes')))
    return () => {
      live = false
    }
  }, [workspace])

  return (
    <div className="max-w-5xl">
      <PageHeader
        title="Recipes"
        subtitle="One-off AI work captured so it can be run again: each run is scored, and each new version says what changed and why."
      />

      {error && <div className="text-sm text-destructive">Couldn’t load recipes: {error}</div>}
      {!error && rows === null && <Loading />}
      {rows && rows.length === 0 && (
        <div className="text-sm text-muted-foreground">
          No recipes yet. An agent captures one from a piece of work with the <code>recipe-capture</code> skill.
        </div>
      )}
      {rows && rows.length > 0 && (
        <div className="overflow-x-auto">
          <table className="w-full border-collapse text-sm">
            <thead>
              <Tr rule="bottom" head="xs">
                <Th density="tight">Recipe</Th>
                <Th density="tight">For</Th>
                <Th density="tight" align="right">Version</Th>
                <Th density="tight" align="right">Runs</Th>
                <Th density="tight">Last run</Th>
              </Tr>
            </thead>
            <tbody>
              {rows.map((r) => (
                <Tr rule="bottom-last" top key={r.slug}>
                  <Td density="tight">
                    <Link className="font-medium hover:underline" to={scoped(`/recipes/${r.slug}`)}>{r.title}</Link>
                    {r.purpose && <div className="text-xs text-muted-foreground">{r.purpose}</div>}
                  </Td>
                  <Td density="tight"><ScopeBadge recipe={r} /></Td>
                  <Td density="tight" numeric align="right">{r.latest_version == null ? '—' : `v${r.latest_version}`}</Td>
                  <Td density="tight" numeric align="right">{r.run_count ?? 0}</Td>
                  <Td density="tight">
                    {r.last_run ? (
                      <>
                        <Link className="text-[12px] font-medium hover:underline" to={scoped(`/recipes/${r.slug}/runs/${r.last_run.ext_id}`)}>
                          {r.last_run.title?.trim() || `Run ${r.run_count ?? 1} · v${r.last_run.version}`}
                        </Link>
                        <span className="ml-1 text-[11px] text-muted-foreground">{shortDate(r.last_run.created_at)}</span>
                        <MetricValues headline={r.last_run.headline} specs={specsFor(r.metrics, [r.last_run.headline])} limit={3} />
                      </>
                    ) : (
                      <span className="text-muted-foreground">not run yet</span>
                    )}
                  </Td>
                </Tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  )
}

/** Whose list a recipe reads: the workspace's, a project's or an agent's. */
export function ScopeBadge({ recipe }: { recipe: Pick<Recipe, 'access_scope' | 'project' | 'agent'> }) {
  if (recipe.access_scope === 'project') {
    return <StatusBadge tone="primary">Project {recipe.project?.split('/').pop()}</StatusBadge>
  }
  if (recipe.access_scope === 'agent') {
    return <StatusBadge tone="special">Agent {recipe.agent}</StatusBadge>
  }
  return <StatusBadge tone="neutral">Workspace</StatusBadge>
}
