import { ActorAvatar } from '@/components/people/ActorChip'

/** A participant's initial in a ring of its own colour (the shared avatar, tinted). */
export function MemberAvatar({ slug, hue, size = 'md' }: { slug: string; hue: string; size?: 'sm' | 'md' }) {
  return <ActorAvatar actor={{ kind: 'agent', slug }} hue={hue} size={size === 'sm' ? 'sm' : 'lg'} />
}
