/** Everything a page's code gets by name, besides React: the kit and its helpers (listed in apps/dynamic_views/guide.py). */
import { dates } from './dates'
import {
  BarChart, Badge, Button, Card, Empty, FieldInput, FieldInputs, FieldValues, FileInput, Form, Grid, Input, Link, Loading,
  Select, Slot, Stack, Stat, Table, TextArea,
} from './kit'
import { ConnectPrompt, Dialog, Money, MoneyInput } from './kitExtras'
import { money } from './money'

export const KIT = {
  Card, Stat, Badge, Table, BarChart, Link, Empty, Loading, Grid, Stack, Form, Button, Input, TextArea, Select,
  FileInput, FieldInput, FieldInputs, FieldValues, Slot, Dialog, Money, MoneyInput, ConnectPrompt, money, dates,
}
