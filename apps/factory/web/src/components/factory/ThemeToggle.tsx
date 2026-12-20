import { Icon } from '@/components/factory/Icon'
import { ToggleGroup } from 'radix-ui'
import { cn } from 'cn'
import { setTheme, useTheme, type ThemeChoice } from '@/theme'

const OPTIONS: { value: ThemeChoice; label: string }[] = [
  { value: 'system', label: 'Системная тема' },
  { value: 'light', label: 'Светлая тема' },
  { value: 'dark', label: 'Тёмная тема' },
]

export function ThemeToggle({ className }: { className?: string }) {
  const theme = useTheme()
  return (
    <ToggleGroup.Root
      type="single"
      value={theme}
      onValueChange={(next) => {
        const option = OPTIONS.find((item) => item.value === next)
        if (option) setTheme(option.value)
      }}
      aria-label="Тема оформления"
      className={cn('theme', className)}
    >
      {OPTIONS.map(({ value, label }) => (
        <ToggleGroup.Item
          key={value}
          value={value}
          aria-label={label}
          title={label}
          className="size-11 desk:size-8"
        >
          <Icon name={value} />
        </ToggleGroup.Item>
      ))}
    </ToggleGroup.Root>
  )
}
