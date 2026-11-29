"""The checks a team member ticks before work goes to the client. Seeded once; administrators change them afterwards."""

DEFAULT_QA = {
    'creative': ['Spelling and wording are correct', 'Brand colours, logo and fonts are right', 'Size and format match where it will be used',
                 'Contact details and offer terms are correct', 'Every point in the brief is covered'],
    'video': ['Audio is clear and the levels are even', 'Captions or text are spelled correctly', 'Length and shape suit the platform',
              'Logo, colours and music are approved', 'Every point in the brief is covered'],
    'advertisement': ['Wording and offer match the brief', 'Targeting, budget and dates are as agreed', 'The link goes to the right page',
                      'Image or video meets the platform rules', 'Tracking is in place'],
    'website': ['The change works on a phone and a computer', 'Spelling and links are correct', 'Forms and buttons work',
                'Every point in the brief is covered'],
    'campaign': ['Plan, dates and channels match the brief', 'Every asset in the plan is ready', 'Budget and approvals are recorded',
                 'Every point in the brief is covered'],
    'other': ['Every point in the brief is covered', 'Spelling and details are correct'],
}
