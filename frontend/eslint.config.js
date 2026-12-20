// ESLint flat config（Vue 官方推荐：essential + prettier 关冲突规则）
// 日志规则：业务代码禁止直接 console.*，统一走 @/utils/logger（见 P1 门禁清单）
import pluginVue from 'eslint-plugin-vue'
import prettierConfig from 'eslint-config-prettier'

export default [
  {
    ignores: ['dist/**', 'node_modules/**', 'logs/**'],
  },
  ...pluginVue.configs['flat/essential'],
  prettierConfig,
  {
    files: ['src/**/*.{js,vue}'],
    languageOptions: {
      ecmaVersion: 'latest',
      sourceType: 'module',
      globals: {
        console: 'readonly',
        window: 'readonly',
        document: 'readonly',
        navigator: 'readonly',
        localStorage: 'readonly',
        sessionStorage: 'readonly',
        setTimeout: 'readonly',
        clearTimeout: 'readonly',
        setInterval: 'readonly',
        clearInterval: 'readonly',
        requestAnimationFrame: 'readonly',
        cancelAnimationFrame: 'readonly',
        URL: 'readonly',
        Blob: 'readonly',
        File: 'readonly',
        FormData: 'readonly',
        Event: 'readonly',
        CustomEvent: 'readonly',
        HTMLElement: 'readonly',
        HTMLCanvasElement: 'readonly',
        ResizeObserver: 'readonly',
        MutationObserver: 'readonly',
        getComputedStyle: 'readonly',
        fetch: 'readonly',
      },
    },
    rules: {
      // 存量收紧：no-console 为 warn（不阻断 build），新增代码应走 @/utils/logger
      'no-console': ['warn', { allow: ['warn', 'error'] }],
      'no-unused-vars': ['warn', { argsIgnorePattern: '^_', varsIgnorePattern: '^_' }],
      'vue/multi-word-component-names': 'off',
      // GridPanel/StrategyPanel 的 config prop 为父子双向表单绑定（v-model 直写嵌套字段），
      // 属存量既定模式：降为 warn 并列入 warnings 跟踪，refactor 至 emit 前不阻塞门禁。
      'vue/no-mutating-props': 'warn',
    },
  },
  {
    // 日志封装本身允许直用 console
    files: ['src/utils/logger.js'],
    rules: {
      'no-console': 'off',
    },
  },
]
