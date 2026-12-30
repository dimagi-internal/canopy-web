// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, render } from '@testing-library/react'
import { Component, type ReactNode } from 'react'
import { compile } from './compile'
import { faultOf, isPages, isPagesRejection } from './faults'

afterEach(cleanup)

let caught: unknown = null
class Catch extends Component<{ children: ReactNode }> {
  state = { bad: false }
  static getDerivedStateFromError() { return { bad: true } }
  componentDidCatch(e: unknown) { caught = e }
  render() { return this.state.bad ? null : this.props.children }
}

describe('a page’s own error', () => {
  it('is its type and the line of the page’s code', () => {
    vi.spyOn(console, 'error').mockImplementation(() => undefined)
    const View = compile('function View({ data }) {\n  const n = 1\n  return <p>{data.none.name}{n}</p>\n}')
    render(<Catch><View data={{}} /></Catch>)
    expect(faultOf(caught)).toEqual({ error: 'TypeError', line: 3 })
    expect(isPages(caught)).toBe(true)
  })

  it('is counted at the page’s line that called the app’s shared code', () => {
    vi.spyOn(console, 'error').mockImplementation(() => undefined)
    const shared = '\n\nconst nameOf = (row) => row.none.name\nfunction Row() {\n  return <p>{nameOf({})}</p>\n}'
    const Calls = compile('function View() {\n  return <p>{nameOf({})}</p>\n}', 'View', shared)
    render(<Catch><Calls /></Catch>)
    expect(faultOf(caught)).toEqual({ error: 'TypeError', line: 2 })
    const Draws = compile('function View() {\n  return <Row />\n}', 'View', shared)
    render(<Catch><Draws /></Catch>)
    expect(faultOf(caught)).toEqual({ error: 'TypeError', line: 0 })
    expect(isPages(caught)).toBe(true)
  })

  it('has the line of a syntax error, found before the code ran', () => {
    let error: unknown
    try { compile('function View() {\n  return <div>\n}') } catch (e) { error = e }
    expect(faultOf(error).error).toBe('SyntaxError')
    expect(faultOf(error).line).toBeGreaterThan(0)
  })

  it('is not one from code that only runs in the frame', () => {
    const theirs = Object.assign(new Error('x'), { stack: 'Error: x\n    at chrome-extension://abc/content.js:1:2' })
    expect([isPages(theirs), isPagesRejection(theirs)]).toEqual([false, false])
    expect(isPagesRejection('no stack')).toBe(true)
    expect(faultOf(null)).toEqual({ error: 'Error', line: 0 })
  })
})
