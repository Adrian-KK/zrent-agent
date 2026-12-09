# ZRent Harbor Testnet Walkthrough

The team ran this flow with a Concordium Testnet wallet on 10 December 2026. Apartment **C02-6A** has a demo rent of **USD 7,220** and an income threshold of **USD 21,660** per month. The issuer supplied synthetic income data, and the rent was scaled to **7.22 testnet CCD**.

| Step | Recorded result |
| --- | --- |
| Income pre-check | The wallet saved a synthetic income credential registered at `13363:0`. ZRent accepted the wallet proof for C02-6A. [Income credential registration](https://ccdexplorer.io/testnet/transaction/a90925fe25d8330a094278c2f6240af15df0b40f15f181f395df88f5fa2f27cb) |
| First rent | The wallet transferred 7,220,000 microCCD and ZRent showed the payment as confirmed. [Rent transfer](https://ccdexplorer.io/testnet/transaction/47d0aebd697eae70b5d72f0883d0195794d2ae559e0a35a0e770e670724c5c09) |
| Move-in and Residence | After demo move-in confirmation, the wallet saved the Residence credential registered at `13364:0`. [Residence credential registration](https://ccdexplorer.io/testnet/transaction/c1584b0c9864d614059d923c516cf2758c9e745927f2f602a6607275586e332a) |
| Parking eligibility | A Residence proof qualified the renter for the community's Garden parking zone. |
| Verified resident review | The renter approved the exact review text before publishing. The public feed displayed the verified-resident label and kept the author's identity hidden. |
| Gym booking | A separate Residence proof confirmed a gym booking. The confirmation card and bookings list agreed. External calendar synchronization was pending during the recorded run. |

The team checked the three linked transactions against the Concordium Testnet wallet proxy. All returned finalized and successful. ZRent records the proof decisions, review and reservation off-chain. The demo uses a sample property and test assets.

A production pilot would add independently authenticated property staff, production credential issuers and a live operator badge. See the [project overview](../README.md) for how to run the code locally.
