// @vitest-environment jsdom
import { afterEach, describe, expect, it } from 'vitest'
import { cleanup, render, screen } from '@testing-library/react'
import { compile, transpile } from './compile'

afterEach(cleanup)

describe('compile', () => {
  it('turns JSX defining View into a component that gets the kit and hooks as globals', () => {
    const View = compile(`
      function View({ data }) {
        const [n] = useState(data.items.length);
        return <Card title="Open"><Stat label="Tasks" value={n} /><Badge tone="success">ok</Badge></Card>;
      }
    `)
    render(<View data={{ items: [1, 2, 3] }} />)
    expect(screen.getByText('Open')).toBeTruthy()
    expect(screen.getByText('3')).toBeTruthy()
    expect(screen.getByText('ok')).toBeTruthy()
  })

  it("gives a page the app's shared code by name, and the page's own names win over it and the kit", () => {
    const shared = `const LABEL = 'shared'; function Tag({ children }) { return <Badge>{children}</Badge> }
      function twice(n) { return n * 2 } function viaTwice(n) { return twice(n) }`
    const View = compile(`const LABEL = 'page'; const Dialog = 'mine'; const money = 5
      function twice() { return 0 }
      function View() { return <Tag>{LABEL + ' ' + Dialog + ' ' + money + ' ' + viaTwice(4)}</Tag> }`, 'View', shared)
    render(<View />)
    expect(screen.getByText('page mine 5 8')).toBeTruthy()
  })

  it('says when it is the shared code that does not compile, and never takes a View from it', () => {
    expect(() => compile('function View() { return null }', 'View', 'function x( {')).toThrow(/shared code/)
    expect(() => compile('function View() { return twice(1) }', 'View', 'function twice(n) { return n }')).not.toThrow()
  })

  it('accepts TypeScript annotations and `const View =`', () => {
    const View = compile(`const View = ({ scope }: { scope: { workspace: { name: string } } }) => <p>{scope.workspace.name}</p>;`)
    render(<View scope={{ workspace: { name: 'Dimagi' } }} />)
    expect(screen.getByText('Dimagi')).toBeTruthy()
  })

  it('refuses code that defines no View, and reports a syntax error', () => {
    expect(() => compile('function Other() { return null }')).toThrow(/does not define/)
    expect(() => compile('function View( { return <div> }')).toThrow()
  })

  it('draws a tag written right after a keyword, as a minifier leaves it', () => {
    const View = compile(`
      const Row=({n})=>{switch(n){case 1:return<b>one</b>;default:return<><i>many</i></>}};
      function*rows(){yield<Row n={1}/>;yield<Row n={2}/>}
      function View(){if(typeof<b/>!=="object")return<p>no</p>;else return<div>{[...rows()].map((r,k)=><span key={k}>{r}</span>)}</div>}
    `)
    render(<View />)
    expect(screen.getByText('one')).toBeTruthy()
    expect(screen.getByText('many')).toBeTruthy()
    expect(screen.queryByText('no')).toBeNull()
  })

  it('leaves names that only end in a keyword alone', () => {
    expect(transpile('const myreturn = 1; x.return\n(<p/>)')).not.toMatch(/return React/)
    expect(transpile('function View() { return <p/> }')).toContain('return React.createElement(')
  })
})
