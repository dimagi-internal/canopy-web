/**
 * Turn a view's code (JSX defining `function View(props)`) into a component.
 *
 * Runs ONLY inside the frame: an opaque origin with `connect-src 'none'`, so the
 * `new Function` below runs code that has no cookies, no canopy DOM and no network.
 * Sucrase strips JSX (and any TypeScript annotations) to `React.createElement`
 * calls; the result is evaluated with React, its hooks and the kit passed in as
 * parameters — never as globals the page around it could share.
 */
import * as React from 'react'
import { transform } from 'sucrase'
import { pageStartsAfter, VIEW_FILE } from './faults'
import { KIT } from './kitNames'

export type ViewComponent = React.ComponentType<Record<string, unknown>>

const HOOKS = {
  useState: React.useState,
  useEffect: React.useEffect,
  useMemo: React.useMemo,
  useCallback: React.useCallback,
  useRef: React.useRef,
  useReducer: React.useReducer,
  Fragment: React.Fragment,
}

/** Sucrase replaces `<div` where it stands, so a tag written right after a keyword (`return<div>`, as a
 *  minifier leaves it) joins it: `returnReact.createElement(`, a name nobody defined. Part them again. */
const JOINED = /(?<![\w$.])(return|yield|case|typeof|void|delete|default|else|await|throw|in|of|new|instanceof|do|extends)(?=React\.(?:createElement\(|Fragment\b))/g

export function transpile(code: string): string {
  return transform(code, {
    transforms: ['jsx', 'typescript'],
    jsxRuntime: 'classic',
    production: true,
  }).code.replace(JOINED, '$1 ')
}

/**
 * `shared` is the app's shared code (its manifest's `shared`): what it declares, the page uses by name. The page is
 * its own scope inside it, and both are inside the kit's, so a page's `Card` or `money` is the page's: a name added to
 * the kit or the shared code never breaks a page that already uses it.
 */
export function compile(code: string, name: 'View' | 'Fill' = 'View', shared = ''): ViewComponent {
  const js = transpile(code)
  let common = ''
  try {
    common = shared ? transpile(shared) : ''
  } catch (e) {
    throw new Error(`the app's shared code: ${e instanceof Error ? e.message : String(e)}`)
  }
  const names = ['React', ...Object.keys(HOOKS), ...Object.keys(KIT)]
  const values = [React, ...Object.values(HOOKS), ...Object.values(KIT)]
  const page = `return (function () {\n${js}\n;return typeof ${name} === "undefined" ? undefined : ${name};\n})();`
  const body = `"use strict";\nreturn (function () {\n${common}\n;${page}\n})();\n//# sourceURL=${name === 'View' ? VIEW_FILE : 'canopy-fill.js'}`
  if (name === 'View') pageStartsAfter(common)
  const factory = new Function(...names, body) as (...args: unknown[]) => unknown
  const View = factory(...values)
  if (typeof View !== 'function') {
    throw new Error(`the code does not define \`function ${name}(props)\``)
  }
  return View as ViewComponent
}

/** A workspace's slot fill (`function Fill(props)`), for the kit's <Slot>. */
export function compileFill(code: string, shared = ''): ViewComponent {
  return compile(code, 'Fill', shared)
}
