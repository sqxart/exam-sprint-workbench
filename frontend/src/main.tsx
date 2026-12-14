import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import './styles/tokens.css'
import App from './App'

// 全局基础样式先于各模块加载，保留模块对密度与断点的局部调整。
createRoot(document.getElementById('root')!).render(<StrictMode><App /></StrictMode>)
