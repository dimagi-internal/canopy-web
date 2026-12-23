import type { StatusTone } from 'canopy-ui/lib'

import type { ProductProblemsOut } from '@/api/products'
import { relativeAge } from '@/lib/relativeAge'

// WHETHER CANOPY HEARS FROM A PRODUCT, IN WORDS. The one place that reads `state`, `parts` and `built_in`, so the badge,
// the sentence under it and an empty list never disagree. A silent product never reads as a healthy one.

type Heard = Pick<ProductProblemsOut, 'state' | 'parts' | 'built_in' | 'last_report_at' | 'last_test_at' | 'release'>

export interface Reporting {
  tone: StatusTone
  badge: string
  sentence: string
  /** What an empty list of open problems says. */
  emptyTitle: string
}

const PART: Readonly<Record<string, string>> = {
  web: 'website', worker: 'background worker', installed: 'installed copy',
}

/** A part of a product in words; a `source` this page does not know keeps its own name. */
export function partName(source: string): string {
  return PART[source] ?? `“${source}” part`
}

/** A release as people quote it: the start of its commit. */
export function shortRelease(release: string): string {
  return release.slice(0, 12)
}

export function reporting(page: Heard, now = new Date()): Reporting {
  const ago = (at: string | null) => relativeAge(at, now, { seconds: false, words: true })
  if (page.state === 'never') return neverReported(page, ago)
  if (page.state === 'stopped') {
    return {
      tone: 'destructive',
      badge: 'Stopped reporting',
      sentence: `Canopy last heard from this product ${ago(page.last_report_at)}. What is listed may be out of date.`,
      emptyTitle: 'Nothing listed, but the product has stopped reporting.',
    }
  }

  const from = page.release ? `, from release ${shortRelease(page.release)}` : ''
  const lastReport = `Last report ${ago(page.last_report_at)}${from}.`
  const silent = page.parts.filter((part) => part.state === 'stopped')
  if (silent.length === 0) {
    return { tone: 'success', badge: 'Reporting', sentence: lastReport, emptyTitle: 'No open problems.' }
  }
  const who = silent.length === 1 ? `the ${partName(silent[0].source)}` : `${silent.length} parts`
  return {
    tone: 'destructive',
    badge: `${who[0].toUpperCase()}${who.slice(1)} stopped reporting`,
    sentence: [
      lastReport,
      ...silent.map((part) => `Canopy last heard from the ${partName(part.source)} ${ago(part.last_report_at)}.`),
    ].join(' '),
    emptyTitle: `Nothing listed, but ${who} stopped reporting.`,
  }
}

function neverReported(page: Heard, ago: (at: string | null) => string): Reporting {
  if (page.built_in) {
    return {
      tone: 'neutral',
      badge: 'No report yet',
      sentence: 'Canopy has not reported its own errors yet, so an empty list says nothing about it.',
      emptyTitle: 'No report yet.',
    }
  }
  const test = page.last_test_at ? ` A test error arrived ${ago(page.last_test_at)}.` : ''
  return {
    tone: 'neutral',
    badge: 'Not connected',
    sentence: `This product has never reported its errors, so an empty list says nothing about it.${test}`,
    emptyTitle: 'Not connected yet.',
  }
}
