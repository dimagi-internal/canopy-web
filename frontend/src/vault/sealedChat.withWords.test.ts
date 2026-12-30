import { expect, it } from 'vitest'
import { withWords } from './sealedChat'

it('keeps what the server marked on the row when its opened words take over', () => {
  const row = { plaintext: '', content: { redacted: 'sensitive', client_id: 'c1', sent_back: true } }
  expect(withWords(row, { plaintext: 'The rota is ready.', content: { usage: { context_tokens: 9 } } })).toEqual({
    plaintext: 'The rota is ready.', content: { usage: { context_tokens: 9 }, client_id: 'c1', sent_back: true } })
})
