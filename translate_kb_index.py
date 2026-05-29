import json

# Translation dictionary
translations = {
    # 盟约相关
    "共同防衛陣當\n予備隊員-狙撃": "协防阵营 预备狙击",
    "不屈\n予備隊員-先鋒": "不屈 预备先锋",
    "不屈\n予備隊員-、先鋒": "不屈 预备先锋",
    "医療\n予備隊員-医療": "医疗 预备医疗",
    "出撃\n準備-前鋒": "出击 准备先锋",
    "出撃\n準備-近戦": "出击 准备近战",
    "出撃\n準備-狙击": "出击 准备狙击",
    "出撃\n準備-重装": "出击 准备重装",
    "出撃\n準備-医療": "出击 准备医疗",
    "出撃\n準備-補助": "出击 准备辅助",
    "出撃\n準備-特殊": "出击 准备特殊",
    "出撃\n準備-召唤": "出击 准备召唤",

    # 职业名称
    "前鋒": "先锋",
    "近戦": "近战",
    "狙击": "狙击",
    "重装": "重装",
    "医療": "医疗",
    "補助": "辅助",
    "特殊": "特殊",
    "召唤": "召唤",
    "先鋒": "先锋",
    "術師": "术师",
    "護衛": "护卫",

    # 技能效果
    "攻撃力": "攻击力",
    "防御力": "防御力",
    "生命力": "生命力",
    "攻撃速度": "攻击速度",
    "再配置": "再部署",
    " COST": " COST",
    "コスト": "cost",
    "攻撃": "攻击",
    "防御": "防御",
    "魔法攻撃": "法术攻击",
    "範囲": "范围",
    "足枷": "枷锁",
    "石化": "石化",
    ".Bind": "束缚",
    ".bind": "束缚",

    # 状态效果
    "攻撃力向上": "攻击力提升",
    "防御力向上": "防御力提升",
    "攻撃速度向上": "攻击速度提升",
    "移動速度向上": "移动速度提升",
    "被ダメージ時": "受击时",
    "死亡時": "死亡时",
    "発動": "发动",
    "毎秒": "每秒",
    "初回": "首次",
    "付与": "赋予",
    "強化": "强化",

    # 地形效果
    "足場": "脚架",
    "地形": "地形",
    "高低差": "高低差",

    # 敌方单位
    "対象": "对象",
    "敵": "敌",
    "味方": "我方",
    "的全敌人": "的所有敌人",
    "範囲内": "范围内",
    " ближ": "近战",
    "遠距": "远程",

    # 模式相关
    "衛戍": "卫戍",
    "プロト": "原型",
    "プロトコル": "协议",
    "プロトコル・": "协议-",
    "protocol": "协议",

    # 其他常见词
    "追加": "追加",
    "加算": "加算",
    "乗算": "乘算",
    " teamskill": "team skill",
    "teamskill": "队伍技能",
    "チームスキル": "队伍技能",
    "共鳴": "共鸣",
    "共振": "共振",
    "精査": "细查",
    "優先": "优先",
    "発動条件": "发动条件",
    "効果": "效果",
    "持続": "持续",
    "解除": "解除",
    "なし": "无",
    "初期": "初始",
    "最大": "最大",
    "Lv.": "等级",
    " tier": "  tier",
}

# Read the file
with open('F:/OCR识别/kb_index.json', 'r', encoding='utf-8') as f:
    data = json.load(f)

entries = data.get('entries', {})
translated_count = 0

# Try to translate each untranslated entry
for key, value in entries.items():
    if value.get('t'):  # Already has translation
        continue

    translated = None

    # Try exact match first
    if key in translations:
        translated = translations[key]
    else:
        # Try partial matches - check if key contains any translation pattern
        for pattern, trans in translations.items():
            if pattern in key:
                translated = trans
                break

        # If no match, try to construct translation from parts
        if not translated:
            # Split by newline and translate each part
            parts = key.split('\n')
            translated_parts = []
            for part in parts:
                if part in translations:
                    translated_parts.append(translations[part])
                else:
                    # Check if part contains any known pattern
                    found = False
                    for pattern, trans in translations.items():
                        if pattern in part:
                            translated_parts.append(trans)
                            found = True
                            break
                    if not found:
                        translated_parts.append(part)

            if translated_parts and any(p != parts[i] for i, p in enumerate(translated_parts)):
                translated = ' '.join(translated_parts)

    if translated:
        value['t'] = translated
        translated_count += 1
        print(f"Translated: {key[:50]}... -> {translated[:30]}")

print(f"\nTotal translated: {translated_count}")

# Save the file
with open('F:/OCR识别/kb_index.json', 'w', encoding='utf-8') as f:
    json.dump(data, f, ensure_ascii=False, indent=2)

print("File saved!")