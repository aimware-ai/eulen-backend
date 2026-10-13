"""The scenario suite Deep Research's stop calibration is chosen and held against (§12.3).

One question per language and the same eleven passages in each, so the two calibrations are
asked the *same* things: a run reading the topic, a run reading something unrelated, a run
reading the same ground twice, and a run whose later evidence opens a new sub-topic. The
passages are short and written for the suite — enough to exercise the term units, not a
substitute for measuring on Eulen's own corpora, which the configuration's comments say the
defaults still need.
"""

from __future__ import annotations

from dataclasses import dataclass

from eulen.agent.stopcondition import Evidence

EN_QUERY = "What were the causes of the French Revolution?"
AR_QUERY = "ما هي أسباب الثورة الفرنسية؟"


@dataclass(frozen=True, slots=True)
class Corpus:
    language: str
    query: str
    topic: tuple[Evidence, ...]
    """Seven passages, seven sources, all on the question. The last two restate the first
    five's ground in other words."""

    elsewhere: tuple[Evidence, ...]
    """Four passages, four sources, none on the question."""

    adjacent: tuple[Evidence, ...]
    """Two passages on a neighbouring subject — new material, not an answer to the question."""


EN = Corpus(
    language="en",
    query=EN_QUERY,
    topic=(
        Evidence(
            "a",
            "The French Revolution began in 1789 after years of fiscal crisis. The monarchy had "
            "borrowed heavily to fund wars, and the burden of taxation fell on the Third Estate "
            "while the nobility and clergy were largely exempt.",
        ),
        Evidence(
            "b",
            "Enlightenment writers such as Voltaire and Rousseau challenged royal absolutism and "
            "inherited privilege. Their ideas about natural rights and popular sovereignty spread "
            "through salons, pamphlets and cafes across Paris.",
        ),
        Evidence(
            "c",
            "Poor harvests in 1788 raised the price of bread sharply. Urban workers spent most of "
            "their wages on food, and hunger fed anger at the court, which seemed indifferent to "
            "ordinary suffering.",
        ),
        Evidence(
            "d",
            "Royal debt and the cost of supporting the American War of Independence pushed the "
            "crown toward bankruptcy. Attempts by finance ministers to tax the privileged orders "
            "were blocked by the parlements.",
        ),
        Evidence(
            "e",
            "The Estates General met in May 1789 for the first time in 175 years. Disputes over "
            "voting by order or by head led the Third Estate to declare itself a National "
            "Assembly.",
        ),
        Evidence(
            "f",
            "Fiscal crisis and unequal taxation, with the nobility exempt, were central causes of "
            "the revolution; bread prices after the 1788 harvest and Enlightenment ideas about "
            "rights turned grievance into revolt.",
        ),
        Evidence(
            "g",
            "Historians point to royal debt from wars, privilege in taxation, food shortages and "
            "Enlightenment criticism of absolutism as the long-term causes of the revolution in "
            "France.",
        ),
    ),
    elsewhere=(
        Evidence(
            "w",
            "Photosynthesis converts light energy into chemical energy inside chloroplasts, "
            "where chlorophyll absorbs red and blue light to drive the synthesis of glucose.",
        ),
        Evidence(
            "x",
            "Mitochondria produce most of a cell's ATP through oxidative phosphorylation, passing "
            "electrons along a chain of proteins embedded in the inner membrane.",
        ),
        Evidence(
            "y",
            "During DNA replication the helicase unwinds the double helix and polymerase builds "
            "a complementary strand, proofreading each nucleotide as it is added.",
        ),
        Evidence(
            "z",
            "Ribosomes translate messenger RNA into protein, reading three nucleotides at a time "
            "and matching each codon with a transfer RNA carrying an amino acid.",
        ),
    ),
    adjacent=(
        Evidence(
            "h",
            "Napoleon Bonaparte seized power in the coup of 18 Brumaire in 1799, ending the "
            "Directory. His campaigns reshaped the borders of Europe and spread the Napoleonic "
            "Code.",
        ),
        Evidence(
            "i",
            "The Congress of Vienna in 1815 restored many monarchies and redrew European "
            "frontiers, balancing the great powers after two decades of war.",
        ),
    ),
)

AR = Corpus(
    language="ar",
    query=AR_QUERY,
    topic=(
        Evidence(
            "a",
            "بدأت الثورة الفرنسية عام 1789 بعد سنوات من الأزمة المالية. اقترضت الملكية مبالغ ضخمة "
            "لتمويل الحروب، وتحملت الطبقة الثالثة عبء الضرائب بينما أُعفي النبلاء ورجال الدين.",
        ),
        Evidence(
            "b",
            "تحدى كتّاب التنوير مثل فولتير وروسو الحكم المطلق والامتيازات الموروثة. وانتشرت أفكارهم "
            "عن الحقوق الطبيعية وسيادة الشعب عبر الصالونات والمنشورات والمقاهي في باريس.",
        ),
        Evidence(
            "c",
            "أدى ضعف المحاصيل عام 1788 إلى ارتفاع حاد في سعر الخبز. أنفق العمال في المدن معظم "
            "أجورهم على الطعام، وتغذّى الغضب على البلاط الذي بدا غير مبالٍ بمعاناة الناس.",
        ),
        Evidence(
            "d",
            "دفعت ديون التاج وتكاليف دعم حرب الاستقلال الأمريكية الملكية نحو الإفلاس. وأحبطت "
            "البرلمانات محاولات وزراء المالية فرض الضرائب على الطبقات المتميزة.",
        ),
        Evidence(
            "e",
            "اجتمعت الطبقات العامة في مايو 1789 لأول مرة منذ 175 عامًا. وأدى الخلاف حول التصويت "
            "بحسب الطبقة أو بحسب الرؤوس إلى إعلان الطبقة الثالثة نفسها جمعية وطنية.",
        ),
        Evidence(
            "f",
            "كانت الأزمة المالية وعدم عدالة الضرائب مع إعفاء النبلاء من الأسباب المركزية للثورة، "
            "وحوّلت أسعار الخبز بعد محصول 1788 وأفكار التنوير عن الحقوق التذمر إلى ثورة.",
        ),
        Evidence(
            "g",
            "يشير المؤرخون إلى ديون التاج الناجمة عن الحروب وامتيازات الضرائب ونقص الغذاء ونقد "
            "التنوير للحكم المطلق بوصفها الأسباب البعيدة للثورة في فرنسا.",
        ),
    ),
    elsewhere=(
        Evidence(
            "w",
            "يحوّل التمثيل الضوئي الطاقة الضوئية إلى طاقة كيميائية داخل البلاستيدات الخضراء، حيث "
            "تمتص الكلوروفيل الضوء الأحمر والأزرق لبناء الغلوكوز.",
        ),
        Evidence(
            "x",
            "تنتج الميتوكوندريا معظم الطاقة في الخلية عبر الفسفرة التأكسدية، إذ تنتقل الإلكترونات "
            "على سلسلة من البروتينات المثبتة في الغشاء الداخلي.",
        ),
        Evidence(
            "y",
            "أثناء تضاعف الحمض النووي تفك الهيليكاز الحلزون المزدوج وتبني البوليميراز خيطًا "
            "مكملًا مع مراجعة كل نيوكليوتيد عند إضافته.",
        ),
        Evidence(
            "z",
            "تترجم الريبوسومات الحمض النووي الريبوزي الرسول إلى بروتين، فتقرأ ثلاث قواعد في كل "
            "مرة وتطابق كل رامزة مع ناقل يحمل حمضًا أمينيًا.",
        ),
    ),
    adjacent=(
        Evidence(
            "h",
            "استولى نابليون بونابرت على السلطة في انقلاب الثامن عشر من برومير عام 1799 منهيًا "
            "حكومة الإدارة. وأعادت حملاته رسم حدود أوروبا ونشرت القانون المدني النابليوني.",
        ),
        Evidence(
            "i",
            "أعاد مؤتمر فيينا عام 1815 كثيرًا من الملكيات ورسم حدود أوروبا من جديد، موازنًا بين "
            "القوى الكبرى بعد عقدين من الحروب.",
        ),
    ),
)

CORPORA = (EN, AR)
