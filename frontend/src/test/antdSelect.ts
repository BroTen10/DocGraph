import { fireEvent } from '@testing-library/react'
import userEvent from '@testing-library/user-event'

/**
 * antd / rc-select 的**语义化**驱动（测试工具；不依赖 `.ant-select-item-option` 等内部 class）。
 *
 * 为什么不用 class 选择器：rc-select 同时渲染两份列表——可见下拉（`.ant-select-item-option`
 * 等内部 class）与一份 `height:0;overflow:hidden` 的 **a11y listbox**（`role="option"`）。
 * 按 class 取不仅脆弱，还容易点到影子节点上（点了没反应）。
 *
 * 语义接口：rc-select 把"当前高亮项"写到 combobox 的 `aria-activedescendant`，
 * 指向 a11y listbox 里的一个 `role="option"`，它的 `textContent` 就是该选项的 **value**
 * （不是 label）⇒ 本工具**按 value 匹配**。
 *
 * 键盘事件用 `fireEvent.keyDown` 直接打在 combobox 上：antd Modal（rc-dialog）有焦点陷阱，
 * jsdom 下点击后焦点未必停在输入框，`userEvent.keyboard` 会打空（浏览器里点一下就会聚焦）。
 */
const KEY_CODES: Record<'ArrowDown' | 'Enter' | 'Escape', number> = {
  ArrowDown: 40,
  Enter: 13,
  Escape: 27,
}

function press(combobox: HTMLElement, key: 'ArrowDown' | 'Enter' | 'Escape') {
  fireEvent.keyDown(combobox, {
    key,
    keyCode: KEY_CODES[key],
    which: KEY_CODES[key],
    bubbles: true,
  })
}

/** 当前高亮项的 **value**（rc-select 的 a11y listbox 只暴露 value）。 */
function activeOptionValue(combobox: HTMLElement): string {
  const id = combobox.getAttribute('aria-activedescendant')
  const node = id ? document.getElementById(id) : null
  return (node?.textContent ?? '').trim()
}

/** 打开下拉并列出全部选项 **value**（顺序 = 键盘顺序；回到已见项即停）。 */
export async function listSelectOptions(combobox: HTMLElement, max = 20): Promise<string[]> {
  await userEvent.click(combobox)
  const seen: string[] = []
  const first = activeOptionValue(combobox)
  if (first) seen.push(first)
  for (let index = 0; index < max; index += 1) {
    press(combobox, 'ArrowDown')
    const value = activeOptionValue(combobox)
    if (!value || seen.includes(value)) break
    seen.push(value)
  }
  press(combobox, 'Escape')
  return seen
}

/** 按 **value** 选中一项（找不到 ⇒ 抛错，绝不静默点空）。 */
export async function pickSelectOption(
  combobox: HTMLElement,
  value: string,
  max = 20,
): Promise<void> {
  await userEvent.click(combobox)
  for (let index = 0; index < max; index += 1) {
    if (activeOptionValue(combobox) === value) {
      press(combobox, 'Enter')
      return
    }
    press(combobox, 'ArrowDown')
  }
  press(combobox, 'Escape')
  throw new Error(`select option value ${JSON.stringify(value)} not found`)
}
