import { useState, type JSX } from 'react'

import type { ProductProblemsOut } from '@/api/products'
import { Ago } from '@/components/Ago'
import { ProductConnection } from '@/pages/pulse/ProductConnection'

const INSTALL = (slug: string): string => `# in your AppConfig.ready()
from canopy_sdk.django import errors
errors.install("${slug}", release=settings.APP_RELEASE)`

/** Whether the reader has something to connect: they manage it, and it is not Canopy itself. */
export function mayConnect(page: ProductProblemsOut): boolean {
  return page.may_manage && !page.built_in
}

/** How to make a product report its errors, for the people who manage it. */
export function ConnectSteps({ page }: { page: ProductProblemsOut }): JSX.Element {
  // As it was when the page opened: the steps must not fold up on the reader when the first report arrives.
  const [startsOpen] = useState(page.state === 'never')
  return (
    <details open={startsOpen} className="rounded-lg border border-border bg-card p-4 text-[13px]"
             data-testid="product-connect">
      <summary className="cursor-pointer font-semibold text-foreground">Connect this product</summary>
      <ol className="mt-3 list-decimal space-y-3 pl-5 text-muted-foreground">
        <li>
          Choose how it proves who it is: its host site, or a product key.
          <ProductConnection product={page.product} workspace={page.workspace} />
        </li>
        <li>
          Install <code>dimagi-canopy</code> 0.48 or newer and start it with the product. It covers web requests and
          background jobs, and errors your code catches and logs.
          <pre className="mt-1 overflow-x-auto rounded-md bg-muted p-2 text-[12px] text-foreground">{INSTALL(page.product)}</pre>
        </li>
        <li>
          Send a test error: <code>python manage.py canopy_test_error</code>. This page then says when it arrived. It does
          not count as a problem.{page.last_test_at && <> Last one: <Ago at={page.last_test_at} />.</>}
        </li>
      </ol>
      <p className="mt-3 text-[12px] text-muted-foreground">
        It sends the kind of each error, where in the code it happened, how often, the release, a request id and which
        part of the product had it. Never the message, the data, or who was using it.
      </p>
    </details>
  )
}
