import react from '@vitejs/plugin-react'
import { defineConfig } from 'vitest/config'

export default defineConfig({
  plugins: [react()],
  test: {
    environment: 'jsdom',
    setupFiles: ['./src/test/setup.ts'],
    // antd 页面级用例在 jsdom 下渲染较慢，并行跑整个套件时默认 5s 容易因 CPU 争抢超时
    // （用例本身正常，只是被拖慢），这里放宽到 30s。
    //
    // Task E6.3 C4：`DocTypesPage` / `CheckIntentsPage` 各挂了一张本体候选卡片
    // （antd Card + Empty + 关闭时才挂载的 Modal），jsdom 下每个 antd 组件首次挂载都要
    // 走一遍 cssinjs 注入；`OntologyAliasReadonly.test.tsx` 的检查项用例本身已 ~13s
    // （大量逐字符输入），加卡片后 ~15s ⇒ 20s 只剩 5s 余量，并行跑整个套件时会假超时。
    // 放宽的是**超时**，不是断言：用例失败仍然会红。
    testTimeout: 30000,
  },
})
