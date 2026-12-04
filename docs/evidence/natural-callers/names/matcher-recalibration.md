# Fallback name matcher and exact-factor controls

Run `python tools/recalibrate_name_matching.py --check`. The replay reads the archived plans, raw checks and waveforms, verifies their digests and runs the current bank against all 200 retained inputs with exact DOB and suffix. It replays all 296 live STT observations, including 96 for earlier name nominations. The original outcomes are preserved. No new audio was recognized for this comparison. [Machine-readable results](matcher-recalibration.json)

The 20 hard and 30 plain tags were selected under the original rule. They retain their original subjects, rankings and file digest. This is an in-sample comparison on one set of synthetic speech recordings. The plain result gives no assurance about a new recording, voice or speaker.

## Final observations by condition

| Cohort | Clean original → revised | Noise | Codec | Noise and codec |
| --- | --- | --- | --- | --- |
| hard | 20/20 → 20/20 | 6/20 → 13/20 | 11/20 → 17/20 | 1/20 → 2/20 |
| plain | 30/30 → 30/30 | 26/30 → 30/30 | 28/30 → 30/30 | 17/30 → 27/30 |

The hard cohort had six carrier-only finals in combined noise and codec. Across all 296 earlier and final observations there were ten carrier-only finals. Those transcripts provide no name proof. Other hard finals lost components or were unrelated; recognized “Connor” and “Jordan” remain refusals for their intended subjects. Each caller must still speak the full name. When the recording provides insufficient evidence, ask the caller to repeat it clearly or spell it and apply the existing verification and handoff rules. The replay did not measure those recovery turns.

## Negative and shortened-name controls

The revised rule accepted 0/14,504 observed nontarget inputs when testing each target's name independently. Of those pairings, 14,014 contained recovered name text. Combining those transcriptions with each peer's actual exact factors resolved a wrong person in 0/14,504 cases. Single-factor substitutions accepted 0/27,528. The same exact DOB and mobile suffix occur for C001 and C031; the name still controls which account can verify. The final roster replay had zero wrong-person matches as well. The archive covers the enrolled directory and these particular transcripts.

| Deliberate control with exact factors | Trials | Original accepted for subject | Revised accepted for subject |
| --- | ---: | ---: | ---: |
| Empty name | 50 | 0 | 0 |
| One component | 149 | 0 | 0 |
| One component with one edit | 149 | 0 | 0 |
| Omitted first or last component | 100 | 0 | 82 |
| Same outer deletion with one edit | 100 | 1 | 40 |
| Omitted middle component | 49 | 0 | 0 |
| Same middle deletion with one edit | 49 | 0 | 0 |
| Replaced middle with a peer's middle | 2,205 | 124 | 79 |
| Peer middle with one final-letter edit | 2,205 | 17 | 72 |
| Peer middle with one edit at each edge | 2,205 | 1 | 69 |
| Earlier enrolled name for the same account | 24 | 0 | 1 |

Partials carry risk when the exact factors already belong to the target. Two compatible components can pass despite an omitted outer component, a changed middle, or an earlier similar enrollment. The bank checks name evidence in addition to both exact factors. This is a fictional verification policy, with no speaker authentication.

Raising the minimum whole score from 0.66 to 0.67 loses one retained plain combined-condition observation. Requiring a two-thirds score for each supported component loses one plain codec observation. Requiring support for all enrolled components rejects more deliberate omissions and misses genuine transcripts with lost components. The archived machine-readable results include all three alternatives.

## Final 50 × 4 panel

Cells show original/revised name verification, with `1` for accepted and `0` for refused. Each is one saved live STT observation.

| Subject | Tag | Enrollment | Source wave | Clean | Noise | Codec | Noise and codec |
| --- | --- | --- | --- | --- | --- | --- | --- |
| C001 | hard | Kavya Raman Nair | wave-02 | 1/1 | 0/0 | 0/0 | 0/0 |
| C002 | hard | Gurdeep Singh Sandhu | wave-01 | 1/1 | 0/1 | 1/1 | 0/0 |
| C005 | hard | Farida Irfan Khan | wave-02 | 1/1 | 1/1 | 0/1 | 0/0 |
| C008 | hard | Bhupen Ranjit Deka | wave-01 | 1/1 | 1/1 | 0/1 | 0/0 |
| C009 | hard | Sonam Wangchuk Bodh | wave-01 | 1/1 | 0/0 | 0/0 | 0/0 |
| C011 | hard | Nivedita Srinivasa Rao | wave-01 | 1/1 | 1/1 | 1/1 | 0/0 |
| C013 | hard | Sangeeta Raghunath Mahapatra | wave-01 | 1/1 | 0/0 | 1/1 | 1/1 |
| C015 | hard | Rinchen Dolkar Bhutia | wave-01 | 1/1 | 0/0 | 1/1 | 0/0 |
| C016 | hard | Afreen Najma Shaikh | wave-01 | 1/1 | 0/1 | 0/1 | 0/0 |
| C017 | hard | Satyajit Suresh Jagtap | wave-01 | 1/1 | 0/1 | 1/1 | 0/0 |
| C019 | hard | Devasis Amrit Barua | wave-01 | 1/1 | 0/1 | 1/1 | 0/0 |
| C023 | hard | Lakshmikanth Bhadresh Acharya | wave-01 | 1/1 | 1/1 | 1/1 | 0/0 |
| C024 | hard | Masuma Jamil Hussain | wave-01 | 1/1 | 0/1 | 0/1 | 0/0 |
| C026 | hard | Raj Raman Menon | wave-04 | 1/1 | 0/0 | 0/1 | 0/1 |
| C031 | hard | Zorinpuii Lalthanzara | wave-01 | 1/1 | 0/1 | 1/1 | 0/0 |
| C036 | hard | Yashodhan Devendra Bendre | wave-01 | 1/1 | 1/1 | 1/1 | 0/0 |
| C039 | hard | Sathvika Shankar Hegde | wave-01 | 1/1 | 0/1 | 0/0 | 0/0 |
| C041 | hard | Pranav Anil Salunkhe | wave-01 | 1/1 | 0/0 | 0/1 | 0/0 |
| C046 | hard | Kala Raman Velu | wave-02 | 1/1 | 0/0 | 1/1 | 0/0 |
| C047 | hard | Kankana Satyabrata Mohanty | wave-01 | 1/1 | 1/1 | 1/1 | 0/0 |
| C003 | plain | Tashi Norbu Lama | wave-02 | 1/1 | 1/1 | 1/1 | 1/1 |
| C004 | plain | Reena Arjun Sen | wave-03 | 1/1 | 1/1 | 0/1 | 0/0 |
| C006 | plain | Lokesh Raghavendra Gowda | wave-01 | 1/1 | 0/1 | 1/1 | 0/1 |
| C007 | plain | Rupal Hitesh Zaveri | wave-01 | 1/1 | 1/1 | 1/1 | 0/1 |
| C010 | plain | Harini Raman Iyer | wave-02 | 1/1 | 1/1 | 1/1 | 1/1 |
| C012 | plain | Rohit Arun Deshpande | wave-01 | 1/1 | 1/1 | 1/1 | 1/1 |
| C014 | plain | Joshua Thomas Mammen | wave-01 | 1/1 | 0/1 | 1/1 | 0/0 |
| C018 | plain | Mrinalini Venkatesh Krishnamurthy | wave-01 | 1/1 | 1/1 | 1/1 | 1/1 |
| C020 | plain | Mona Devi Chanu | wave-02 | 1/1 | 1/1 | 1/1 | 0/1 |
| C021 | plain | Chithra Radhakrishnan Pillai | wave-01 | 1/1 | 1/1 | 1/1 | 1/1 |
| C022 | plain | Nandkishore Jitendra Tambe | wave-01 | 1/1 | 1/1 | 1/1 | 0/1 |
| C025 | plain | Angana Pradip Chakraborty | wave-01 | 1/1 | 0/1 | 1/1 | 1/1 |
| C027 | plain | Penpa Chokey Sherpa | wave-01 | 1/1 | 1/1 | 1/1 | 1/1 |
| C028 | plain | Nandita Sanjay Shah | wave-02 | 1/1 | 1/1 | 1/1 | 1/1 |
| C029 | plain | Vaishali Chandrakant Pawar | wave-01 | 1/1 | 0/1 | 1/1 | 0/1 |
| C030 | plain | Nazia Anwar Syed | wave-03 | 1/1 | 1/1 | 1/1 | 1/1 |
| C032 | plain | Vijay Kumar Murugan | wave-02 | 1/1 | 1/1 | 1/1 | 1/1 |
| C033 | plain | Longjam Iromcha Meitei | wave-01 | 1/1 | 1/1 | 1/1 | 1/1 |
| C034 | plain | Pratibha Mohan Srivastava | wave-01 | 1/1 | 1/1 | 1/1 | 1/1 |
| C035 | plain | Arif Umar Malik | wave-02 | 1/1 | 1/1 | 1/1 | 1/1 |
| C037 | plain | Riya Manas Sen | wave-02 | 1/1 | 1/1 | 1/1 | 0/1 |
| C038 | plain | Tenzin Lhamo Dolma | wave-01 | 1/1 | 1/1 | 1/1 | 1/1 |
| C040 | plain | Simran Vikram Gill | wave-04 | 1/1 | 1/1 | 1/1 | 0/1 |
| C042 | plain | Shravani Ramakrishna Adiraju | wave-01 | 1/1 | 1/1 | 1/1 | 0/1 |
| C043 | plain | Manpreet Amaninder Gill | wave-01 | 1/1 | 1/1 | 1/1 | 1/1 |
| C044 | plain | Nilanjana Ranjan Bose | wave-02 | 1/1 | 1/1 | 1/1 | 1/1 |
| C045 | plain | Mohammad Arif Rahman | wave-02 | 1/1 | 1/1 | 1/1 | 0/1 |
| C048 | plain | Nina Rani Das | wave-03 | 1/1 | 1/1 | 0/1 | 0/0 |
| C049 | plain | Vishwapriya Nagesh Shenoy | wave-01 | 1/1 | 1/1 | 1/1 | 1/1 |
| C050 | plain | Arshdeep Kaur Ahluwalia | wave-01 | 1/1 | 1/1 | 1/1 | 0/1 |
